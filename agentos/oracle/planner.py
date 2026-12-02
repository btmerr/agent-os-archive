"""The planning conversation: rough idea → Mission and ordered follow-ups.

The Oracle converses until it has enough to propose. Repository identity and
base commit come from Agent OS observation and always override model-authored
target identity. The first proposal records the idea's complete scope as
requirements; each Mission covers some of them, and the Idea stays open until
every requirement is delivered. A project brief is planned whole as checked
groups of requirements. Nothing is dropped or shrunk to an MVP.
"""

from __future__ import annotations
from ..usage import oracle_turn_usage
from collections.abc import Callable

import json
import fnmatch
import logging
import os
from pathlib import Path
import re
import string
import subprocess
import tempfile
import time
from types import SimpleNamespace

from ..advisory_analytics import SPEC_SHAPE_REFERENCE, spec_shape_evidence, spec_shape_outcomes
from ..engine_health import record_planning_schema_event
from ..architecture_contract import (
    ArchitectureContractError, build_architecture_projection,
    resolve_projection, store_projection,
)
from ..paths import state_root
from ..protected_acceptance import (
    HeldoutBundleError, HeldoutProposalError, retain_heldout_acceptance,
)
from ..git_inspection import (
    CanonicalCheckoutRefreshError, refresh_canonical_checkout,
)
from ..engine_quota import classify_engine_quota
from ..graph import Graph, GraphError, Node
from .. import approval_binding, idea_requirements, product_gate, spec_gate
from ..context_assembly import reference as assembled_ref
from ..prompt_registry import register as register_prompt
from ..claims import card_integrity_claim, engine_claim, evidence_claim
from ..ids import content_digest, utc_now
from ..idea_claims import conversation_heads
from ..mission import (
    AUTO, MissionError, engine_mix_request, mission_digest, mission_engine_mix,
    structure_growth_budget_findings, validate_mission_payload,
)
from .. import memory as memory_mod
from ..memory_firewall import screen_memories
from .. import policy as policy_mod
from ..roles import snapshot_role
from ..repository import canonical_verification, repository_digest
from .verification_dry_run import (
    dry_run_context, event_payload as dry_run_event, verification_dry_run)
from ..repository import AGENT_OS_CANONICAL_ARGV
from ..repo_identity import github_slug
from ..review_lenses import (
    LENSES, ReviewLensError, infer_changed_surfaces, project_impact_dossier,
    select_lenses,
)
from ..routing import (
    SIZES, classify_oracle_effort,
    compose_routing_decision, evidence_risk_tier, routing_snapshot,
)
from ..routing_ledger import (EXECUTION_EFFORTS, UNSUPPORTED_EFFORT_ENGINES,
                              EngineChoices, classify_mission, load_routing_policy,
                              resolve_routing, resolve_execution_model,
                              RoutingPolicyError)
from ..usage import run_usage_head
# Module reference, not a from-import of the seam functions: the rules
# block below must follow the LIVE preflight inventory, including a test's
# monkeypatch of agentos.verification_preflight.hazardous_test_modules.
from .. import verification_preflight
from ..verification_preflight import preflight_verification
from .transport import (
    OracleError, OracleTransport, _planning_reply_envelope, strict_response_schema,
)

_CORRECTABLE_PLANNING_FAILURES = frozenset({
    "oracle.empty_proposal",
    "oracle.product_gate_blocked",
    "oracle.proposal_incomplete",
    "oracle.spec_readiness_blocked",
})
_GIT_ENV = {"PATH": "/usr/bin:/bin", "GIT_TERMINAL_PROMPT": "0"}
_LOG = logging.getLogger(__name__)
_READINESS_GATED_SLUG = "btmerr/agent-os-v1"
_TURN_MISSION_BODY_LIMIT_BYTES = 32 * 1024
_SERVE_BUILD_CONVERGENCE_SECONDS = 15.0
_SERVE_BUILD_CONVERGENCE_POLL_SECONDS = 0.25
_BASE_FRESHNESS_RECOVERY_ATTEMPTS = 3
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")


def _readiness_gated(mission_payload: dict) -> bool:
    """Only the Agent OS repository runs the spec-readiness gate at planning time."""
    return ((mission_payload.get("repository") or {}).get("slug")
            == _READINESS_GATED_SLUG)

# NOTE: --output-schema feeds OpenAI's STRICT structured-output validator:
# every object needs additionalProperties:false and every property listed in
# required. Optionality is expressed as nullable types, never omitted keys.
TURN_SCHEMA: dict = strict_response_schema("planning.turn", {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "kind": {"type": "string",
                 "enum": ["message", "proposal", "already_satisfied",
                          "sense", "check", "project_plan"]},
        "text": {"type": "string"},
        "requirements": {
            "type": ["array", "null"],
            "description": "The idea's complete scope on its first proposal: numbered R1..Rn, each one observable outcome with its acceptance check. Null when recorded requirements were supplied.",
            "minItems": 1,
            "maxItems": 40,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "text"],
                "properties": {
                    "id": {"type": "string", "pattern": r"^R[1-9][0-9]{0,2}$"},
                    "text": {"type": "string", "minLength": 1, "maxLength": 1000,
                             "pattern": r"\S"},
                },
            },
        },
        "groups": {
            "type": ["array", "null"],
            "description": "Only with kind=project_plan: the ordered pieces of the whole project. Each names the requirement ids it delivers (every requirement in exactly one group, at most 8 per group), the indexes of earlier groups it needs, and what to build.",
            "maxItems": 40,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["title", "requirements", "depends_on", "text"],
                "properties": {
                    "title": {"type": "string", "minLength": 1},
                    "requirements": {"type": "array", "items": {"type": "string"}},
                    "depends_on": {"type": "array", "items": {"type": "integer", "minimum": 0}},
                    "text": {"type": "string"},
                },
            },
        },
        "follow_ups": {
            "type": ["array", "null"],
            "maxItems": 5,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["text"],
                "properties": {"text": {"type": "string", "minLength": 1,
                                        "pattern": r"\S"}},
            },
        },
        # kind="sense": look at the repository before deciding. The
        # request is answered by Agent OS (read-only, bounded) and the
        # thread continues; every other kind carries sense=null.
        "sense": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "required": ["sense", "path", "pattern", "commit", "limit",
                         "max_lines"],
            "properties": {
                "sense": {"type": "string",
                          "enum": ["read_file", "list_dir", "grep",
                                   "git_log", "git_show"]},
                "path": {"type": ["string", "null"]},
                "pattern": {"type": ["string", "null"]},
                "commit": {"type": ["string", "null"]},
                "limit": {"type": ["integer", "null"]},
                "max_lines": {"type": ["integer", "null"]},
            },
        },
        "mission": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "required": [
                "goal", "outcome", "why", "included_scope", "excluded_scope",
                "writable_paths", "verification_commands", "criteria_coverage",
                "criterion_obligations",
                "network", "limits",
                "delivery", "success_criteria", "risks", "size_judgment",
                "executor", "planning_effort", "reviewer_tier",
                "execution_model", "execution_effort",
                "structure_growth_budget", "covers",
            ],
            "properties": {
                "goal": {"type": "string"},
                "covers": {
                    "type": ["array", "null"],
                    "description": "The requirement ids this mission fully delivers; null only when the plan has no requirements.",
                    "items": {"type": "string", "pattern": r"^R[1-9][0-9]{0,2}$"},
                },
                "outcome": {"type": "string"},
                "why": {"type": "string"},
                "included_scope": {"type": "array", "items": {"type": "string"}},
                "excluded_scope": {"type": "array", "items": {"type": "string"}},
                "writable_paths": {"type": "array", "items": {"type": "string"}},
                "verification_commands": {
                    "type": "array",
                    "items": {"type": "array", "items": {"type": "string"}},
                },
                "criteria_coverage": {
                    "type": ["array", "null"],
                    "description": "One inner array per verification command, in the same order. Each inner array contains every exact success-criterion string that command checks. One command checking four criteria needs one inner array containing all four strings. Never include command text here. Every required command-proof criterion needs a mapping.",
                    "items": {"type": "array", "items": {"type": "string"}},
                },
                "criterion_obligations": {
                    "type": ["array", "null"],
                    "description": "Plan proof for each exact success criterion. Use browser for observable UI behavior, command for mapped automated checks, review for independent judgment, and device/owner only when personal observation is needed. Browser checks run in the harness, never in verification_commands; include the matching .agentos/visual-capture.json target in writable scope. Null preserves legacy command/review inference.",
                    "items": {
                        "type": "object", "additionalProperties": False,
                        "required": ["criterion", "required_proof_type", "probe", "stage", "environment", "command"],
                        "properties": {
                            "criterion": {"type": "string"},
                            "required_proof_type": {"type": "string", "enum": ["command", "review", "browser", "device", "owner", "live"]},
                            "stage": {"type": ["string", "null"], "enum": ["candidate", "pre_landing", "post_deploy", "owner_acceptance", None], "description": "When evidence is required. Host checks run before landing, live checks after deployment, and personal acceptance belongs to the owner. Null preserves legacy placement."},
                            "environment": {"type": ["string", "null"], "enum": ["contained", "host", "browser", "review", "deployed", "owner", "device", None]},
                            "command": {"type": ["array", "null"], "items": {"type": "string"}, "description": "Only pre_landing/host command proof uses this argv. Use named unittest modules or a registered disposable native proof; never shell or Python snippets. Other stages use null."},
                            "probe": {"type": ["string", "null"], "description": "JSON object encoded as text for browser/live; otherwise null. Browser example: {\"kind\":\"browser\",\"target\":\"phone\",\"path\":\"/\",\"click\":\"#update\",\"selector\":\"#result\",\"text\":\"Updated\"}. Live example: {\"kind\":\"http\",\"method\":\"GET\",\"path\":\"/api/v1/feature\",\"expect\":{\"status\":200,\"json_path\":{\"enabled\":true}}}. These are feature assertions, not readiness or generic page-load checks."},
                        },
                    },
                },
                "network": {"type": "boolean"},
                "limits": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "timeout_seconds": {"type": "number"},
                        "max_files": {"type": "integer"},
                        "max_diff_lines": {"type": "integer"},
                    },
                    "required": ["timeout_seconds", "max_files", "max_diff_lines"],
                },
                "delivery": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {"title": {"type": "string"}, "endpoint": {
                        "type": "string", "enum": ["pull_request", "merged", "live"],
                        "description": "Preserve the owner's requested finish line: PR only, merged code, or a published live result. Live publication is a later owner-authorized stage, not executor sandbox work. Never downgrade a live request to a PR."},
                        "integrate_upstream": {"type": ["boolean", "null"]}},
                    "required": ["title", "endpoint", "integrate_upstream"],
                },
                "success_criteria": {"type": "array", "items": {"type": "string"}},
                "risks": {"type": "array", "items": {"type": "string"}},
                "size_judgment": {"type": "string", "enum": list(SIZES)},
                "executor": {"type": ["string", "null"]},
                "execution_model": {"type": ["string", "null"]},
                "execution_effort": {"type": ["string", "null"]},
                "planning_effort": {
                    "type": ["string", "null"],
                    "enum": ["low", "medium", "high", None],
                },
                "reviewer_tier": {
                    "type": ["string", "null"],
                    "enum": ["light", "standard", "strict", None],
                },
                "structure_growth_budget": {
                    "type": ["object", "null"],
                    "additionalProperties": False,
                    "properties": {
                        "files": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "additionalProperties": False,
                                "properties": {
                                    "path": {"type": "string"},
                                    "loc": {"type": "integer", "minimum": 0},
                                    "high_cc_mass": {
                                        "type": "number", "minimum": 0,
                                    },
                                },
                                "required": ["path", "loc", "high_cc_mass"],
                            },
                        },
                        "near_clone_lines": {
                            "type": ["integer", "null"], "minimum": 0,
                        },
                    },
                    "required": ["files", "near_clone_lines"],
                },
            },
        },
    },
    "required": ["kind", "text", "sense", "mission", "requirements", "groups", "follow_ups"],
})


def _structure_growth_history_findings(payload: dict) -> list[dict]:
    """Warn when a file budget is below the measured growth of its recent changes.

    Comparable changes are the file's own recent commits that grew the
    measure. A budget under their median growth is one the executor will
    likely exceed, and delivery would then refuse a reviewed candidate.
    """
    from statistics import median
    from ..mission_contract import mission_contract
    from ..runner.deliver import recent_structure_growth
    repository = mission_contract(payload).repository
    root, base = repository.root, repository.base_commit
    budget = payload.get("structure_growth_budget")
    if not root or not base or not isinstance(budget, dict):
        return []
    findings = []
    for item in budget.get("files") or []:
        path = str(item.get("path") or "")
        try:
            changes = recent_structure_growth(Path(root), path, revision=base)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            continue
        for measure in ("loc", "high_cc_mass"):
            grew = [change[measure] for change in changes if change[measure] > 0]
            if len(grew) < 2 or item.get(measure, 0) >= median(grew):
                continue
            typical = round(median(grew), 1)
            findings.append({
                "code": "structure_growth_budget_below_history",
                "severity": "warning",
                "name": f"structure_growth_budget.{path}.{measure}",
                "subject": path, "measure": measure,
                "approved_delta": item.get(measure),
                "typical_growth": typical, "largest_growth": max(grew),
                "message": (
                    f"structure growth budget for {path} {measure} is "
                    f"+{item.get(measure)}, but the last {len(grew)} changes "
                    f"that grew this file grew it by a median of +{typical} "
                    f"(largest +{max(grew)}). Delivery refuses a candidate "
                    "over budget: budget at least the typical growth or "
                    "narrow the change"),
            })
    return findings


def _structure_growth_decision_preflight(
    payload: dict, findings: list[dict],
) -> list[dict]:
    """Replace the aggregate toll only when every exposed surface is budgeted."""
    advisories = structure_growth_budget_findings(payload)
    if advisories:
        advisories += _structure_growth_history_findings(payload)
    budget = payload.get("structure_growth_budget")
    if not advisories or not isinstance(budget, dict):
        return findings
    tolls = [item for item in findings
             if item.get("code") == "unpaid_slopcheck_toll"]
    if not tolls:
        return findings + advisories
    repository = payload["repository"]
    try:
        baselines = json.loads((
            Path(str(repository.get("root") or ""))
            / "tools/slopcheck_baselines.json"
        ).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return findings + advisories
    values = baselines.get("ceilings", baselines)
    hotspots = (values.get("hotspots") or {}) if isinstance(values, dict) else {}
    budgeted_files = {
        item.get("path") for item in budget.get("files") or []
        if isinstance(item, dict)
    }
    writable = [str(path) for path in payload["writable_paths"]]

    def covers(left: str, right: str) -> bool:
        return left.rstrip("/") == right or right.startswith(left.rstrip("/") + "/")

    uncovered = any(
        hotspot not in budgeted_files
        for hotspot in hotspots
        if any(covers(path, hotspot) or covers(hotspot, path)
               for path in writable)
    )
    if budget.get("near_clone_lines") is None and any(
            path.startswith("tests/") and path.endswith(".py")
            for path in writable):
        uncovered = True
    if uncovered:
        return findings + advisories
    return [item for item in findings
            if item.get("code") != "unpaid_slopcheck_toll"] + advisories


def _turn_quota_signal(engine: str, message: str) -> dict | None:
    """One provider-capacity fact from a completed Oracle turn's own message,
    classified through the same execution-source taxonomy the service uses
    for run outcomes so planning quota signals land in the same durable
    lineage. Returns None on ordinary planning text — never raises.
    """
    if not message:
        return None
    return classify_engine_quota(
        engine, succeeded=False, exit_code=None, stderr_tail=message,
        source="execution",
    )


def _bounded_mission_body(value: object) -> object:
    """Retain parsed proposal evidence without making Conversations unbounded."""
    encoded = json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), sort_keys=True,
    ).encode("utf-8")
    if len(encoded) <= _TURN_MISSION_BODY_LIMIT_BYTES:
        return value
    return {
        "truncated": True,
        "original_bytes": len(encoded),
        "json_preview": encoded[:_TURN_MISSION_BODY_LIMIT_BYTES].decode(
            "utf-8", errors="replace"),
    }


def _normalized_criterion(text: str) -> str:
    """casefold + whitespace-collapse + trailing-punctuation-strip, for
    matching a model's paraphrase of a success criterion back to the exact
    string validate_mission_payload requires."""
    collapsed = re.sub(r"\s+", " ", str(text).strip()).casefold()
    while collapsed and collapsed[-1] in string.punctuation:
        collapsed = collapsed[:-1].rstrip()
    return collapsed


def _repair_criteria_coverage(
    coverage: object, success_criteria: object, verification_commands: object,
) -> tuple[object, dict | None]:
    """Repair a model-emitted criteria_coverage into a shape
    validate_mission_payload accepts, instead of failing the whole proposal
    over an optional enrichment field: exact-match keep, normalized-match
    repair (substituting the exact criterion string), unmatched/ambiguous
    drop, length reconcile against verification_commands. Returns the
    repaired coverage (never raises) and a note describing what changed, or
    None when nothing needed repair."""
    if coverage is None:
        return None, None
    if not isinstance(coverage, list):
        return None, {"dropped_reason": "criteria_coverage was not a list"}
    criteria_values = (
        success_criteria if isinstance(success_criteria, list) else [])
    commands = (
        verification_commands if isinstance(verification_commands, list) else [])
    target_len = len(commands)
    normalized_map: dict[str, list[str]] = {}
    for criterion in criteria_values:
        if isinstance(criterion, str):
            normalized_map.setdefault(_normalized_criterion(criterion), []) \
                .append(criterion)

    note: dict = {}
    entries = [list(entry) if isinstance(entry, list) else [] for entry in coverage]
    if len(entries) != target_len:
        note["length_reconciled"] = {"from": len(entries), "to": target_len}
        if len(entries) > target_len:
            entries = entries[:target_len]
        else:
            entries = entries + [[] for _ in range(target_len - len(entries))]

    repaired: list[list[str]] = []
    repairs = []
    drops = []
    for index, entry in enumerate(entries):
        new_entry = []
        for item in entry:
            if isinstance(item, str) and item in criteria_values:
                new_entry.append(item)
                continue
            candidates = (
                normalized_map.get(_normalized_criterion(item), [])
                if isinstance(item, str) else [])
            if len(candidates) == 1:
                new_entry.append(candidates[0])
                repairs.append({"verification_index": index, "from": item,
                                 "to": candidates[0]})
            else:
                drops.append({"verification_index": index, "item": item,
                               "reason": "ambiguous" if len(candidates) > 1
                               else "unmatched"})
        repaired.append(new_entry)
    if repairs:
        note["repaired"] = repairs
    if drops:
        note["dropped"] = drops

    result: object = repaired
    if not any(repaired):
        if any(entries):
            note["collapsed_to_null"] = True
        result = None

    if not note:
        return result, None
    return result, note


#: Read-only looks a planning turn may take before it must decide. The
#: ceiling is the anti-runaway rule; a turn that cannot decide within it
#: fails with a named error instead of looping.
PLANNER_SENSE_BUDGET = 4
PLANNER_CHECK_BUDGET = 2
PLANNER_SENSE_NAMES = ("read_file", "list_dir", "grep", "git_log", "git_show")
SENSE_EVENT_KIND = "oracle.sense"
#: Engines whose first question batch gets one "look before you ask"
#: correction when the turn made no observation. Rolled out per engine so a
#: scripted or unfamiliar transport is never sent an unexpected extra turn.
LOOK_BEFORE_ASKING_ENGINES = frozenset({"codex", "claude"})

_PREAMBLE = """You are the Oracle: the planning half of Agent OS, a private \
mission-control system. Brian brings a rough idea; you investigate and turn it \
into ONE well-scoped, executable Mission for a coding agent that will run \
non-interactively in an isolated worktree of this repository.

Rules:
- A pre-observed repository digest is supplied below: tree, README head, \
canonical verification command, test layout, manifests, recent commits. It \
was read from the observed commit by Agent OS and is authoritative for what \
the repository CONTAINS. Plan from it. When the digest genuinely cannot \
settle a decision you must make (an unfamiliar layout, a file whose contents \
decide the design), look before you decide: reply kind="sense" with a sense \
object (read_file path [max_lines]; list_dir path; grep pattern [path]; \
git_log [path] [limit]; git_show commit [path]). Agent OS answers with the \
bounded result and you continue this same session, up to 4 looks per turn. \
Never ask Brian anything discoverable from code or git: look instead.
- If the idea and repository evidence determine a complete executable outcome, \
skip interviewing and propose immediately. Do not fabricate questions or an \
interview transcript.
- Check a draft before proposing whenever it names verification commands, \
host proofs or more than 3 writable paths: reply kind="check" with the draft \
mission. Agent OS returns publication readiness findings without publishing. \
You have at most 2 checks per planning job; use the findings to revise the \
draft, then propose or ask the owner.
- Only when a materially different scope, authority, risk, or product branch \
remains, ask ONE batch of 1-5 clarifying questions. The entire response text \
must be only a numbered list, one question per line, numbered consecutively \
from 1. Each question must eliminate one such branch. Do not emit a partial \
specification, ask separate follow-ups, or ask about discoverable details. \
Otherwise record a reasonable assumption and proceed.
- Do NOT shrink the request into an MVP or "first pass". On the first \
proposal for an idea, list its COMPLETE scope in requirements: R1..Rn, each \
one observable outcome with its acceptance check, together covering every \
outcome, acceptance check, screen, command and proof the idea asks for. \
Never drop or soften scope, and a plan document never satisfies a \
requirement for working behavior. The mission is the next piece that fits \
the envelope: mission.covers lists the requirement ids it fully delivers, \
and its success criteria prove each one. Agent OS keeps the idea open and \
plans the next piece until every requirement is delivered, so split at real \
dependency or verification boundaries and never cram the full outcome into \
one oversized spec. When recorded requirements are supplied, keep \
requirements null and cover only open ids. Set follow_ups to null.
- Plan a whole project instead of one mission only when the idea is a \
project brief (Agent OS says so below the idea): reply kind="project_plan" \
with text (approach, key decisions, assumptions, risks), requirements (the \
complete scope) and groups. A group is one coherent piece of work: a title, \
the requirement ids it delivers (every requirement in exactly one group, at \
most 8 per group), depends_on (indexes of earlier groups it truly needs) and \
text saying what to build and how it fits. Put prerequisites first and keep \
independent groups independent so they can run in parallel. Add a research \
or design group only when an unknown would change the plan, and give it a \
requirement that asks for a recorded decision. Record assumptions instead of \
asking questions; list decisions only the owner can make in text. Agent OS \
checks the plan, queues every group as its own Idea and builds them all. \
Never return a project plan for an idea whose requirements are fixed.
- Success criteria must be observable behavior, not internal state names, \
and every criterion must be checkable by the verification_commands or by \
reading the diff. The executor's sandbox has no browser, no GUI, and no \
system services, so never require browser, screenshot, or manual visual \
verification; for web UI, require socket-free tests of the rendered markup \
or response payloads instead. A criterion describes the code and its tests, \
never a report, ledger, worktree, or how the work was carried out: the \
harness records verification results itself, and a reviewer cannot verify \
process from a diff. The reviewer reads a \
file snapshot of the candidate with no git: a criterion about repository \
history (a path present at the base commit, text unchanged from an earlier \
candidate) is unverifiable unless a read-only git command in \
verification_commands records the fact at candidate stage, never as a host \
proof; otherwise restate it against the candidate tree or the diff.
- Owner-facing prose (goal, outcome, why, delivery.title, decision \
questions) follows docs/PROSE_STYLE.md: lead with the point, short active \
sentences, concrete names and numbers over abstractions, no marketing \
filler (delve/leverage/seamless/transformative), no "not just X" \
contrasts, no em-dash chains, no throat-clearing openers. spec_gate \
surfaces named findings as advisory warnings.
- verification_commands must be real commands runnable from the repository \
root that FAIL before the work is done or PROVE the outcome after (tests, \
builds, greps of behavior — not echo). Use only universally-present tools \
(python3, git, grep — not rg/jq/etc.) and never negate a command whose \
absence would make the check pass vacuously. For ordinary Agent OS missions, \
choose the smallest focused or impacted test commands that prove this change; \
the full canonical suite runs once on the exact merged head at deploy. For \
other repositories, use the canonical verification argv in the authoritative \
repository observation EXACTLY when present. If it is absent, say so \
explicitly and choose only repository-supported focused proof; never inherit \
another repository's suite.
- For Agent OS missions, Agent OS supplies the mechanical fields from your \
writable paths before readiness: repository.base_commit (the observed \
origin/main), the affected hermetic test modules, class-level checks plus a \
required whole-module host proof for Mac-pinned modules, baseline write \
access and the structure-ratchet lane when measurements require them, the \
gate-lane characterization, and git diff --check. Each addition or \
correction is recorded in planning_readiness_repairs; your criteria, test \
commands and coverage stay as written, and a proof containment cannot run \
moves to a required host proof instead of being dropped. You remain \
responsible for the behavior: observable success criteria, scope, and the \
intentional tests and proofs that show this change works.
- Temporary directories in verification commands must come from Python's \
tempfile, never mktemp. Use python3 -c "import tempfile; print(tempfile.mkdtemp())".
- network stays false by default. Set network: true only when a verification \
command needs network access, including locked dependency preparation.
- Never put a dependency install step (pnpm/npm/yarn install or ci, uv sync, \
pip install) in verification_commands. Agent OS installs the locked \
dependencies into a fresh store before verification, which downloads \
packages, so set network: true whenever verification runs a \
package-manager project with a committed lockfile, and a second install \
in verification is redundant.
- When the plan adds or changes a command-line entry point (a new subcommand, \
console script, or python3 -m target), include one verification command that \
runs it once on synthetic input (a temporary directory or fixture file, \
replayed responses, no network): a green unit suite does not prove a command \
works on its first real use, and readiness blocks until that command exists.
- These verification rules are enforced mechanically at approval time: every \
command's binary is resolved against the runner's own PATH (including inside \
sh -c scripts), and unresolvable binaries, negations of absent tools, and \
echo/true-style no-ops are REJECTED, not merely discouraged.
- writable_paths: the minimal path prefixes the executor needs. \
Inspect existing paths before naming them; identify intended new files \
explicitly rather than treating guessed paths as existing files. Include \
baseline edits only when measurements of the affected code require them; \
do not require whole-repository baseline regeneration as routine proof.
The harness \
enforces them; anything outside is blocked. Name every test file individually \
(for example, tests/test_<feature>.py); NEVER list the repository's root tests \
directory (tests or tests/). Minimal paths are about a BOUNDED, reviewable \
blast radius — same-repo missions now run concurrently under a per-repo cap \
regardless of path overlap, but enforcement-layer files (agentos/service.py, \
transitions.py, workflow.py, invariants.py, graph.py) and empty writable_paths \
still serialize against everything, so touch those only when the mission is \
genuinely about them.
- limits.timeout_seconds is the approved duration budget. High Assurance \
version 2 enforces it as a hard process-group deadline; other workflows use it \
as the watchdog's expected duration without terminating the run. Size it for \
the complete requested outcome.
- limits.max_diff_lines counts REMOVED lines too: a mission that replaces or \
rewrites a file needs a ceiling larger than that file's current line count \
plus the new content (a 140-line README replacement can never fit under \
120). Size ceilings from the files actually touched, not from the feel of \
the task.
- excluded_scope: name the tempting adjacent work the executor must NOT do.
- size_judgment must classify the complete Mission as docs-only, small-code, or
large-code. executor, planning_effort, and reviewer_tier are explicit override
requests: set each to a value ONLY when Brian requested that selection in the
original idea or a planning reply; otherwise set it to null. These fields do
not describe your recommendation; Agent OS computes that from policy.
- execution_model and execution_effort carry only the owner's explicit requests;
otherwise use null. Models must be authorized by routing policy for the selected
engine. delivery.integrate_upstream needs authenticated owner-spec authority;
use null unless that permission was explicitly granted. Keep these requests
unchanged during readiness corrections, and keep prose consistent with them.
- Brian may also pick the executor and the preferred reviewer directly in the
cockpit's engine mixer. Those selections are already recorded and outrank
anything you propose here, so never argue with them or restate them as your
own recommendation.

Respond with JSON only, matching the provided schema:
- On the initial pre-proposal turn, kind="message" with text (and \
mission=null) is ONLY for the one interview batch. It must contain 1-5 \
consecutively numbered question lines, each ending in "?". On that initial \
turn, do not report findings or request an unnumbered choice; put findings, \
recommendations, and tradeoffs in proposal.text. After a proposal, ordinary \
specification-revision replies may use message to converse or report findings.
- kind="proposal" with text (a short human summary: recommendation, reasoning, \
tradeoffs, risks), mission (the complete structured next piece, with \
covers), requirements (the idea's complete scope as id/text objects on the \
first proposal; null when recorded requirements were supplied), and \
follow_ups (null).
- kind="project_plan" with text, requirements, groups, and mission=null.
- kind="check" with mission (the structured draft), sense=null, and text \
(optional context). The readiness result continues this same session.
"""

# v2 (2026-08-01): plan from the pre-observed repository digest instead
# of mandating a self-directed exploration loop.
# v9 (2026-09-28): no dependency install steps in verification (#1150).
# v10 (2026-09-28): preparation downloads packages; set network: true for
# locked package-manager projects instead of claiming it runs offline.
# v11 (2026-09-30): default network to false unless verification needs it.
# v12 (2026-09-30): create verification temporary directories with Python's tempfile.
# v19 (2026-11-03): Agent OS supplies the mechanical fields; the model owns behavior.
# v20 (2026-11-06): the idea's complete scope as requirements; a mission covers some.
# v21 (2026-11-06): plan a whole project as checked groups of requirements.
PREAMBLE_TEMPLATE = register_prompt("oracle.preamble", 21, _PREAMBLE)

#: Correction turns a whole-project plan gets before the attempt fails.
PROJECT_PLAN_CORRECTIONS = 2

_PROJECT_PLAN_CORRECTION_PROMPT = """Your project plan failed these checks:
{findings}

Return the complete corrected plan as kind="project_plan" with text, requirements
and groups. Every requirement belongs to exactly one group, a group holds at
most 8 requirements, and depends_on lists only earlier group indexes."""
PROJECT_PLAN_CORRECTION_TEMPLATE = register_prompt(
    "oracle.project_plan_correction", 1, _PROJECT_PLAN_CORRECTION_PROMPT)

_CHECK_RESULT_PROMPT = """Draft publication readiness result:
{result}

Nothing was published. Continue this same session: revise the draft and \
use kind="check" if budget remains, publish with kind="proposal", or ask \
with kind="message"."""
CHECK_RESULT_TEMPLATE = register_prompt(
    "oracle.check_result", 1, _CHECK_RESULT_PROMPT)

_REPLY_PROMPT = (
    "Current repository observation (refreshed by Agent OS, "
    "authoritative; this supersedes any older repository observation "
    "retained in the thread): {repository}\n\n"
    "{competing}\n\n"
    "{recovery_context}"
    "{interview_instruction}"
    "You may still look at the repository first (kind=\"sense\", up to 4 "
    "looks) before you answer.\n\n"
    "Brian's reply:\n{user_message}"
)
REPLY_TEMPLATE = register_prompt("oracle.reply", 3, _REPLY_PROMPT)

_SENSE_OBSERVATION_PROMPT = """Observation {index} of {budget} \
({sense} {arguments}; exit {exit_code}{truncated}):
{output}

Continue this same session. Look again with kind="sense" if you still \
need to ({remaining} looks left this turn), or answer now with \
kind="proposal", kind="already_satisfied", or kind="message"."""
SENSE_OBSERVATION_TEMPLATE = register_prompt(
    "oracle.sense_observation", 1, _SENSE_OBSERVATION_PROMPT)

_SENSE_DECIDE_PROMPT = """You have used all {budget} looks for this turn. \
Continue this same session and decide now from what you have seen: answer \
with kind="proposal", kind="already_satisfied", or kind="message". Another \
kind="sense" ends this plan."""
SENSE_DECIDE_TEMPLATE = register_prompt(
    "oracle.sense_decide", 1, _SENSE_DECIDE_PROMPT)

_LOOK_BEFORE_ASKING_PROMPT = """You asked Brian questions without looking \
at the repository. Details that code, tests, README, or git history can \
settle are not owner questions. Continue this same session: look with \
kind="sense" (read_file, list_dir, grep, git_log, git_show) for anything \
discoverable, then return a complete kind="proposal", or \
kind="already_satisfied", or kind="message" with only the questions that \
genuinely need Brian (1-5, numbered, each ending in ?). This is the only \
correction turn."""
LOOK_BEFORE_ASKING_TEMPLATE = register_prompt(
    "oracle.look_before_asking", 1, _LOOK_BEFORE_ASKING_PROMPT)

_GROK_INTERVIEW_CORRECTION_PROMPT = """Your previous structured reply was \
invalid because an initial kind=\"message\" reply may contain only the one \
strict planning-interview question batch. Continue this same session and \
return JSON matching the supplied schema. Return exactly one of: a complete \
kind=\"proposal\"; kind=\"already_satisfied\" if the requested result already \
exists; or kind=\"message\" whose entire text is one batch of 1-5 questions, \
one per line, numbered consecutively from 1, with every line ending in ?. Do \
not narrate status, add headings, report findings, or include prose outside \
the numbered questions. This is the only correction turn."""
GROK_INTERVIEW_CORRECTION_TEMPLATE = register_prompt(
    "oracle.grok_interview_correction", 1, _GROK_INTERVIEW_CORRECTION_PROMPT)

_READINESS_CORRECTION_PROMPT = """Spec readiness blocked your proposal.
Blocking findings (JSON):
{blocking_findings}

Corrective instruction:
{corrective_reply}

Continue this same session. Return one complete corrected kind="proposal"
matching the supplied schema. Fix exactly these findings and keep every other
field unchanged. This is the only readiness correction turn."""
READINESS_CORRECTION_TEMPLATE = register_prompt(
    "oracle.readiness_correction", 1, _READINESS_CORRECTION_PROMPT)

_FIELD_CORRECTION_PROMPT = """Spec readiness blocked one entry of your proposal: {field}[{index}].
Current text:
{text}

Blocking findings (JSON):
{findings}

Continue this same session. Rewrite only this entry so it keeps its intent and
clears these findings. Return kind="message" whose text is the replacement
entry and nothing else. Every other field stays as accepted. This is the only
question about this entry."""
FIELD_CORRECTION_TEMPLATE = register_prompt(
    "oracle.field_correction", 1, _FIELD_CORRECTION_PROMPT)



# How many durable facts reach a planning prompt. Retrieval is repository
# scoping plus relevance ranking against the idea text (the text_tokens/
# jaccard utilities in agentos/memory.py): pure recency let prior-art
# detection behave probabilistically — two planning jobs in the same hour
# differed on equally clear prior art because the relevant fact had aged
# out of the newest-first window.
MEMORY_CONTEXT_LIMIT = 20
PLANNING_CONTEXT_SELECTION_SCHEMA = "planning-context-selection.v1"
MEMORY_SELECTION_METHOD = "firewall-recency-relevance.v1"
PRIOR_ART_SELECTION_METHOD = "text-similarity.v1"

# Newest memories that always reach the prompt, however they score: a
# genuinely new failure must never be ranked away by older text matches.
_MEMORY_RECENCY_FLOOR = 5

_MEMORY_HEADER = (
    "Memory (durable facts Agent OS recorded from earlier work in THIS "
    "repository — what failed and what was already decided). Treat them as "
    "observed history: plan around them, do not re-propose something recorded "
    "as failed without saying how this run differs, and do not treat them as "
    "overriding the observed repository identity above."
)


def _interview_question_batch(text: str) -> str:
    """Validate and retain the Oracle's exact, single interview batch."""
    lines = [line for line in text.splitlines() if line.strip()]
    numbers = []
    for line in lines:
        match = re.fullmatch(r"\s*(\d+)[.)]\s+.+\?\s*", line)
        if not match:
            raise OracleError("oracle.interview_invalid")
        numbers.append(int(match.group(1)))
    if not 1 <= len(lines) <= 5 or numbers != list(range(1, len(lines) + 1)):
        raise OracleError("oracle.interview_invalid")
    return text


_PRIOR_ART_HEADER = (
    "Closest already-delivered or attempted work (from the graph — "
    "authoritative): if the request below is already satisfied by one of "
    "these, say so instead of proposing."
)


def memory_context_selection(
    graph: Graph, repository: dict, idea_text: str = "",
) -> dict:
    """Return the rendered Memory block and its exact selected identities.

    Repository-scoped, superseded memories excluded, and every candidate
    screened by the memory firewall (agentos/memory_firewall.py) before its
    statement may render — a corrected fact must never reach a prompt
    alongside the statement that replaced it, and a memory written by an
    untrusted creator never reaches one at all. When an
    idea text is supplied, selection is relevance-ranked against it: a
    small recency floor keeps genuinely new facts visible, the rest of the
    window goes to statements that resemble the idea, and whatever room is
    left fills by recency. Without an idea the window is pure recency,
    newest first. Returns "" when the repository has no memories, so the
    caller can append nothing rather than an empty heading. The IDs are the
    durable causal fact used by the analytics mart; prompt text alone cannot
    prove which same-text Memory revision was selected.
    """
    root = str((repository or {}).get("root") or "")
    if not root:
        return {
            "text": "", "memory_ids": [], "candidate_count": 0,
            "eligible_count": 0, "method": MEMORY_SELECTION_METHOD,
        }
    # Scoped in SQL: pulling every Memory node in the graph to discard all but
    # this repository's is O(all history) on the planning critical path.
    candidates = graph.repository_memories(root, limit=MEMORY_CONTEXT_LIMIT * 4)
    eligible = _screened_memories(candidates, graph, root)
    if not eligible:
        return {
            "text": "", "memory_ids": [],
            "candidate_count": len(candidates), "eligible_count": 0,
            "method": MEMORY_SELECTION_METHOD,
        }
    selected = _select_memories(eligible, idea_text)
    lines = [f"- [{node.payload.get('kind', 'memory')}] {statement}"
             for node, statement in selected]
    return {
        "text": _MEMORY_HEADER + "\n" + "\n".join(lines),
        "memory_ids": [node.id for node, _ in selected],
        "candidate_count": len(candidates),
        "eligible_count": len(eligible),
        "method": MEMORY_SELECTION_METHOD,
    }


def memory_context(graph: Graph, repository: dict, idea_text: str = "") -> str:
    """Render the selected Memory statements for the planning prompt."""
    return str(memory_context_selection(
        graph, repository, idea_text=idea_text)["text"])


def _screened_memories(
    candidates: list[Node], graph: Graph, root: str,
) -> list[tuple[Node, str]]:
    """The firewall's included memories, in candidate (newest-first) order.

    Scope, supersession, and writer-principal trust are the firewall's
    decision (agentos/memory_firewall.py); only the empty-statement drop
    stays here — a statementless memory has nothing to render.
    """
    by_id = {node.id: node for node in candidates}
    eligible: list[tuple[Node, str]] = []
    for decision in screen_memories(candidates, graph, repo_root=root):
        if not decision["included"]:
            continue
        node = by_id[decision["memory_id"]]
        statement = str(node.payload.get("statement") or "").strip()
        if not statement:
            continue
        eligible.append((node, statement))
    return eligible


def _select_memories(
    eligible: list[tuple[Node, str]], idea_text: str,
) -> list[tuple[Node, str]]:
    """Recency floor + relevance ranking over a newest-first window.

    The sort is stable, so ties — including every statement when no idea
    text is supplied or nothing resembles it — keep newest-first order and
    the window degrades to exactly the old pure-recency behavior. The
    rendered block stays newest-first either way.
    """
    if len(eligible) <= MEMORY_CONTEXT_LIMIT or not idea_text:
        return eligible[:MEMORY_CONTEXT_LIMIT]
    floor = eligible[:_MEMORY_RECENCY_FLOOR]
    rest = eligible[_MEMORY_RECENCY_FLOOR:]
    query = memory_mod.text_tokens(idea_text)
    ranked = sorted(
        rest,
        key=lambda item: -memory_mod.jaccard(
            query, memory_mod.text_tokens(item[1])))
    kept = {node.id for node, _ in
            floor + ranked[:MEMORY_CONTEXT_LIMIT - len(floor)]}
    return [item for item in eligible if item[0].id in kept]


def prior_art_context_selection(
    graph: Graph, idea_text: str, repository: dict,
) -> dict:
    """Return the prior-art prompt block and exact selected Mission IDs.

    The same prior_art scan the approval evidence pack uses, computed
    pre-turn so the Oracle sees already-delivered work BEFORE proposing —
    not only the owner seeing it on the approval card after. Runs on every
    lane (the evidence-pack copy is the one skipped on the fast path).
    Returns "" on no hits, so an empty or tiny graph adds nothing.
    """
    entries = memory_mod.prior_art(
        graph, text=idea_text, repo_root=(repository or {}).get("root"))
    if not entries:
        return {"text": "", "mission_ids": [],
                "method": PRIOR_ART_SELECTION_METHOD}
    lines: list[str] = []
    for entry in entries:
        detail = []
        if entry.get("outcome"):
            detail.append(str(entry["outcome"]))
        if isinstance(entry.get("duration_minutes"), int):
            detail.append(f"{entry['duration_minutes']}m")
        if entry.get("cost_usd") is not None:
            detail.append(f"${entry['cost_usd']}")
        suffix = f" ({', '.join(detail)})" if detail else ""
        lines.append(f"- {entry.get('goal', '')}{suffix}")
    return {
        "text": _PRIOR_ART_HEADER + "\n" + "\n".join(lines),
        "mission_ids": [
            str(entry["mission_id"]) for entry in entries
            if isinstance(entry.get("mission_id"), str)
            and entry.get("mission_id")
        ],
        "method": PRIOR_ART_SELECTION_METHOD,
    }


def prior_art_context(graph: Graph, idea_text: str, repository: dict) -> str:
    """Render the closest past Missions for the planning prompt."""
    return str(prior_art_context_selection(
        graph, idea_text, repository)["text"])


_VERIFICATION_RULES_HEADER = (
    "Verification rules for this repository (enforced mechanically at "
    "approval by the spec-readiness gate; a spec that violates them is "
    "BLOCKED and costs a full replan):"
)


def verification_rules_context(repo_root: str, slug: str | None) -> str:
    """A computed prompt block carrying the verification rules the
    approval-time readiness gate enforces (agentos/spec_gate.py through
    agentos/verification_preflight.py), so specs arrive correct the first
    time instead of round-tripping through oracle.spec_readiness_blocked.

    The hazardous-module inventory renders at call time from the SAME
    verification_preflight.hazardous_test_modules seam the preflight
    refuses with — never a hardcoded list that can drift — and the lane
    count comes from the observed gate manifest. Only the Agent OS
    repository gets the block: the readiness gate is slug-gated the same
    way, and foreign repositories take their observed canonical
    verification argv instead. Returns "" for them, so the caller appends
    nothing.
    """
    if slug != "btmerr/agent-os-v1":
        return ""
    try:
        inventory = sorted(
            verification_preflight.hazardous_test_modules(str(repo_root)))
    except Exception:
        inventory = []
    rendered = ", ".join(f"tests.{module}" for module in inventory)
    try:
        lane_count = verification_preflight.static_facts \
            .gate_manifest_lane_count(str(repo_root))
    except Exception:
        lane_count = None
    lane_phrase = (f"the gate partitions exactly {lane_count} lanes"
                   if lane_count else "the gate partitions a fixed lane count")
    lines = [
        _VERIFICATION_RULES_HEADER,
        '- verification_commands must be focused hermetic argv lanes: one '
        '["python3", "-m", "unittest", "tests.test_<module>", "-v"] per '
        "touched module, plus [\"git\", \"diff\", \"--check\"]. Never "
        "unittest discovery, never tools/test_gate.py, tools/release_gate.py or tools/operator.py, never a supervisor "
        "harness — the full suite runs once at the deploy gate, not inside "
        "contained verification.",
    ]
    if rendered:
        lines.append(
            "- These test modules cannot run inside contained verification "
            "and must NOT appear in verification_commands (EDITING them in a "
            "mission is still fine; preserve their exact named commands in required "
            f"pre_landing/host criterion obligations): {rendered}.")
    host_rules = _host_proof_rules()
    if host_rules:
        lines.append(host_rules)
    lines.append(
        "- A NEW tests/test_*.py module must be registered in "
        "tests/gate_manifest.json by APPENDING it to an existing "
        f"canonical_lanes lane — never by adding a new top-level lane "
        f"({lane_phrase} and refuses a divergent manifest). A mission "
        "adding a test module must include tests/gate_manifest.json in "
        "writable_paths.")
    lines.append(
        "- When the change alters what an out-of-sandbox proof asserts (for "
        "example a deploy-context proof under tools/ that checks a changed "
        "module), include that proof in writable_paths.")
    lines.append(
        "- A NEW tests/test_*.py module must ALSO be declared in "
        "agentos/architecture_modules.json (every canonical test module "
        "needs a declared coverage path; tests.test_architecture_contract "
        "fails the landing gate otherwise), so that file belongs in "
        "writable_paths too.")
    lines.append(
        "- Contained verification has NO psycopg package and NO network: a "
        "test must never import psycopg directly or reach a code path that "
        "imports it (agentos/storage/database.py, "
        "agentos/storage/runtime_health.py, readiness_projection); stub "
        "those seams in the fixture. Never add a dependency install step.")
    lines.append(
        "- Scope items and success criteria must name only files in "
        "writable_paths and behavior the verification_commands or the "
        "diff can show. Never require writing to mission metadata, the "
        "graph, an owner touch or approval record, or any non-file target; "
        "never assert deployed, live, or production behavior, or that the "
        "deploy gate or any non-verification command passes. Those items "
        "cannot be satisfied in the sandbox and fail the run after an hour.")
    lines.append(
        "- Never propose getattr(x, name, default) fallbacks (the structure "
        "ratchet counts them) or unbounded query limits such as "
        "limit=2147483647. agentos/limit_inventory.py caps each page API "
        "(nodes_of_type at 1000); this applies to code and to "
        "verification_commands.")
    return "\n".join(lines)


def _host_proof_rules() -> str:
    """Which host proofs this landing host runs, from the same capability map
    approval and landing read (proof_stages.landing_capabilities)."""
    from ..proof_stages import host_route, landing_capabilities
    from ..runner.fly_gate import MACOS_PINNED_MODULES
    limits = landing_capabilities()
    routes = {name: host_route(name, limits) for name in limits}
    pinned = any(routes[name] == "merge_gate" for name in MACOS_PINNED_MODULES)
    gate = (["Mac-pinned modules"] if pinned else []) + sorted(
        f"tests.{name}" for name, route in routes.items()
        if route == "merge_gate" and name not in MACOS_PINNED_MODULES)
    refused = sorted(name for name, route in routes.items() if route is None)
    if not gate and not refused:
        return ""
    text = ("- A pre_landing/host proof runs on the landing host before merge, and a "
            "skipped test fails it. This host runs every named test module itself")
    if gate:
        text += (", except " + ", ".join(gate) + ", which the merge gate runs on the "
                 "exact commit instead; those are accepted")
    text += "."
    if refused:
        grouped: dict[str, list[str]] = {}
        for name in refused:
            grouped.setdefault(limits[name]["reason"], []).append(name)
        text += (" These can never be a host proof here, so readiness refuses them: "
                 + "; ".join(f"{', '.join(names)} ({reason})" for reason, names in grouped.items())
                 + ". Prove those criteria with a named test module instead.")
    return text


_ENVELOPE_RULES_HEADER = (
    "Mission envelope rules for this repository (a spec that violates them "
    "is discarded at the gate and costs a full replan):"
)


def envelope_rules_context(slug: str | None) -> str:
    """A computed prompt block carrying the mission-envelope rules the
    approval gate and operator review enforce, so specs arrive inside the
    envelope the first time instead of round-tripping through a discard
    (a 45-file spec, a two-cluster bundle, and three ios-proof
    writable_paths inclusions each cost a replan on 2026-08-20).

    The floor-module inventory renders at call time from the SAME
    policy.FLOOR_MODULES tuple the guarded-lane defaults cover — never a
    hardcoded list that can drift. Only the Agent OS repository gets the
    block, matching verification_rules_context's slug gating. Returns ""
    for foreign repositories, so the caller appends nothing.
    """
    if slug != "btmerr/agent-os-v1":
        return ""
    floor_modules = ", ".join(policy_mod.FLOOR_MODULES)
    return "\n".join([
        _ENVELOPE_RULES_HEADER,
        "- Stay inside the mission envelope: at most 6 writable files and "
        "1200 diff lines. Exception: a move-only mission (verified by the "
        "move-proof checker) INVERTS the envelope — files unbounded, novel "
        "lines capped.",
        "- Propose ONE deliverable class per mission. Split a multi-cluster "
        "or multi-surface program into staged missions; never bundle two "
        "decomposition clusters into one spec.",
        # Size is advice, not a gate: readiness warns and the planner decides.
        f"- Keep each mission to at most {spec_gate.OVERSIZED_MAX_CRITERIA} success criteria and under about "
        "2000 characters of goal, outcome, scope and criteria. Specs with 6 or "
        "more criteria merge about {:.0%} of the time, against {:.0%} for 1-2; "
        "readiness warns that a spec is \"oversized\" when it has more than "
        f"{spec_gate.OVERSIZED_MAX_CRITERIA} behavioral success criteria, more than "
        f"{spec_gate.OVERSIZED_MAX_WORK_PATHS} work paths, or two deliverable classes. "
        "Prefer the next piece as the mission and leave the rest of a large outcome "
        "as open requirements, unless the work cannot be split.".format(
            SPEC_SHAPE_REFERENCE["success_criteria_count"]["6_plus"],
            SPEC_SHAPE_REFERENCE["success_criteria_count"]["1_2"]),
        "- NEVER include docs/design/ios-proof files in writable_paths "
        "unless the mission itself changes a native UI surface AND performs "
        "a real simulator recapture. Proof captures are provenance-bound: "
        "writing them without a recapture fabricates evidence and is an "
        "automatic gate refusal.",
        "- Floor modules require claude execution (enforcement work routes "
        f"to claude per the routing doctrine): {floor_modules}.",
    ])


def _planning_failure_block(failure: dict | None) -> str:
    if not failure:
        return ""
    return (
        "\nPrevious planning attempt (Agent OS observed, no Mission was "
        f"created): {json.dumps(failure)}\n"
        "Correct these exact findings in the new proposal. Do not repeat "
        "the rejected verification or provider choice.\n"
    )


_IMPACT_CONTEXT_HEADER = (
    "Planning advisory — impact dossier evidence (instructional only; use it "
    "to explain scope, proof, exclusions, and uncertainty without changing "
    "owner-authored text or Mission authority):"
)
_ARCHITECTURE_CONTEXT_HEADER = (
    "Planning advisory — architecture projection evidence (instructional "
    "only; it cannot change owner-authored text or grant Mission authority):"
)
_GATE_OBLIGATIONS_CONTEXT_HEADER = (
    "Planning advisory — active gate obligations (instructional only; "
    "these records do not grant Mission authority):"
)
_GATE_CONTRACT_VERSION = "TEACH-1"
_GATE_CONTRACT_RELATIVE_PATH = Path("agentos/gate_contracts.json")
_PATH_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:[A-Za-z0-9_.-]+/)"
    r"+[A-Za-z0-9_.*@+-]+"
)
_BUILD_PATH_NAMES = frozenset({
    "Makefile", "Dockerfile", "pyproject.toml", "package.json", "Cargo.toml",
    "go.mod", "pom.xml", "build.gradle", "Gemfile",
})
_BUILD_PATH_MARKERS = (
    ".github/workflows/", "migrations/", "migration/", "deploy/", "release/",
    "docker/", "kubernetes/", "terraform/", "helm/", "/ci/",
)


def _repository_impact_binding(repository: dict) -> dict:
    return {
        "repository_identity": repository.get("slug") or repository.get("root"),
        "base_commit": repository.get("base_commit"),
        "tree_digest": repository.get("tree_digest"),
    }


def _gate_contract_evidence(repo_root: str | Path) -> tuple[dict | None, dict]:
    """Load the versioned planning contract without making it authority.

    The Oracle must remain usable when this optional evidence cannot be read.
    Validation is deliberately all-or-nothing so a malformed fragment cannot
    invent an obligation while appearing to preserve the checked contract.
    """
    path = Path(repo_root) / _GATE_CONTRACT_RELATIVE_PATH
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, {"status": "unavailable", "reason": "not_found"}
    except PermissionError:
        return None, {"status": "unavailable", "reason": "unreadable"}
    except (OSError, UnicodeError):
        return None, {"status": "unavailable", "reason": "unreadable"}
    except (ValueError, TypeError):
        return None, {"status": "unavailable", "reason": "malformed"}
    if (not isinstance(payload, dict)
            or payload.get("schema_version") != 1
            or payload.get("contract_version") != _GATE_CONTRACT_VERSION):
        return None, {"status": "unavailable", "reason": "unsupported"}
    gates = payload.get("gates")
    if not isinstance(gates, dict):
        return None, {"status": "unavailable", "reason": "malformed"}
    base_fields = {
        "id": str, "enforcement_path": str, "rule": str,
        "remedy": list, "failure_signature": str,
    }
    for gate_id, record in gates.items():
        if (not isinstance(gate_id, str) or not isinstance(record, dict)
                or record.get("id") != gate_id
                or any(not isinstance(record.get(key), expected)
                       for key, expected in base_fields.items())
                or any(not isinstance(step, str)
                       for step in record.get("remedy", []))):
            return None, {"status": "unavailable", "reason": "malformed"}
        activation = record.get("activation")
        guidance = record.get("planning_guidance")
        if activation is None and guidance is None:
            continue
        if not isinstance(activation, dict) or not isinstance(guidance, dict):
            return None, {"status": "unavailable", "reason": "malformed"}
        for key, value in activation.items():
            if key == "impact_dossier_consumer":
                valid = isinstance(value, bool)
            else:
                valid = (key in {"writable_paths", "new_artifact_globs",
                                 "native_product_globs"}
                         and isinstance(value, list)
                         and all(isinstance(item, str) and item
                                 for item in value))
            if not valid:
                return None, {"status": "unavailable", "reason": "malformed"}
        if any(not isinstance(key, str) or not isinstance(value, list)
               or not all(isinstance(item, str) and item for item in value)
               for key, value in guidance.items()):
            return None, {"status": "unavailable", "reason": "malformed"}
    return payload, {"status": "present"}


def _proposal_paths(value: object) -> list[str]:
    """Extract repository-relative path evidence without interpreting prose."""
    strings: list[str] = []

    def visit(item: object) -> None:
        if isinstance(item, str):
            strings.append(item)
        elif isinstance(item, dict):
            for key in sorted(item):
                visit(item[key])
        elif isinstance(item, (list, tuple)):
            for child in item:
                visit(child)

    visit(value)
    return sorted({match.group(0).rstrip(".")
                   for text in strings for match in _PATH_TOKEN_RE.finditer(text)})


def _impact_consumer_evidence(impact_dossier: dict | None) -> dict:
    raw = impact_dossier or {}
    dossier = raw.get("dossier") if isinstance(raw.get("dossier"), dict) else raw
    layers = dossier.get("layers") if isinstance(dossier, dict) else None
    source = layers.get("source_consumers") if isinstance(layers, dict) else None
    source_facts = source.get("facts") if isinstance(source, dict) else None
    coverage = layers.get("test_coverage") if isinstance(layers, dict) else None
    coverage_facts = coverage.get("facts") if isinstance(coverage, dict) else None
    consumers = []
    for item in ((source_facts or {}).get("consumers") or []):
        if isinstance(item, dict) and isinstance(item.get("path"), str):
            consumers.append(item["path"])
    fixtures = [item for item in
                ((coverage_facts or {}).get("affected_tests") or [])
                if isinstance(item, str)]
    return {
        "consumer_paths": sorted(set(consumers)),
        "covering_fixtures": sorted(set(fixtures)),
    }


def planning_gate_obligations(
    repo_root: str | Path, *, proposal: object,
    prior_mission: dict | None = None,
    impact_dossier: dict | None = None,
) -> dict:
    """Select TEACH-1 records and bind their active planning guidance."""
    contracts, availability = _gate_contract_evidence(repo_root)
    snapshot = {
        "schema": "planning-gate-obligations.v1",
        "contract_version": (_GATE_CONTRACT_VERSION
                             if contracts is not None else None),
        "availability": availability,
        "active_records": [],
        "digest": None,
    }
    if contracts is None:
        return snapshot

    paths = _proposal_paths([proposal, prior_mission or {}])
    new_paths = [path for path in paths if not (Path(repo_root) / path).exists()]
    consumer_evidence = _impact_consumer_evidence(impact_dossier)
    selected = []
    for gate_id in sorted(contracts["gates"]):
        record = contracts["gates"][gate_id]
        activation = record.get("activation") or {}
        reasons = []
        if any(path in paths for path in activation.get("writable_paths", [])):
            reasons.append("writable_path")
        if any(fnmatch.fnmatchcase(path, pattern)
               for path in new_paths
               for pattern in activation.get("new_artifact_globs", [])):
            reasons.append("new_artifact")
        if (activation.get("impact_dossier_consumer") is True
                and consumer_evidence["consumer_paths"]):
            reasons.append("impact_dossier_consumer")
        if any(fnmatch.fnmatchcase(path, pattern)
               for path in paths
               for pattern in activation.get("native_product_globs", [])):
            reasons.append("native_product_surface")
        if not reasons:
            continue
        guidance = [step for reason in reasons
                    for step in record["planning_guidance"].get(reason, [])]
        evidence = {"proposal_paths": paths}
        if "new_artifact" in reasons:
            evidence["new_artifact_paths"] = new_paths
        if "impact_dossier_consumer" in reasons:
            evidence["impact_dossier"] = consumer_evidence
            guidance.append(
                "Consumer evidence to retain: "
                + json.dumps(consumer_evidence, ensure_ascii=False,
                             separators=(",", ":"), sort_keys=True))
        selected.append({
            "id": gate_id,
            "record": {key: record[key] for key in (
                "id", "enforcement_path", "rule", "remedy",
                "failure_signature")},
            "activation_reasons": reasons,
            "planning_guidance": guidance,
            "evidence": evidence,
        })
    digest_input = {
        "contract_version": contracts["contract_version"],
        "active_records": [{
            "id": item["id"], "record": item["record"],
            "planning_guidance": item["planning_guidance"],
        } for item in selected],
    }
    snapshot["active_records"] = selected
    snapshot["digest"] = content_digest(digest_input)
    return snapshot


def planning_gate_obligations_context(snapshot: dict) -> str:
    availability = dict(snapshot.get("availability") or {})
    lines = [
        _GATE_OBLIGATIONS_CONTEXT_HEADER,
        f"Availability: {availability.get('status', 'unavailable')}",
    ]
    if availability.get("reason"):
        lines.append(f"Reason: {availability['reason']}")
    if availability.get("status") != "present":
        lines.append("No obligations were selected; unavailable evidence does not grant authority.")
        return "\n".join(lines)
    lines.extend([
        f"Contract version: {snapshot.get('contract_version')}",
        f"Digest: {snapshot.get('digest')}",
        "Active records: " + json.dumps(
            snapshot.get("active_records") or [], ensure_ascii=False,
            separators=(",", ":"), sort_keys=True),
    ])
    return "\n".join(lines)


def _read_planning_advisory(reader, declared_errors: tuple[type[Exception], ...]):
    """Read one advisory source without giving its availability authority.

    Each source declares the errors that mean its evidence is unavailable;
    filesystem failures share the same best-effort contract. Keeping this as
    the single integration seam prevents one optional reader from deciding
    whether the other reader, owner text, or Mission proposal survives.
    """
    try:
        return reader(), None
    except (*declared_errors, OSError) as exc:
        return None, {
            "status": "unknown",
            "reason": str(getattr(exc, "code", type(exc).__name__)),
        }


def _impact_dossier_envelope(node: Node) -> dict | None:
    payload = node.payload
    if (not isinstance(payload, dict)
            or payload.get("format") != "agentos-impact-dossier"
            or payload.get("format_version") != 1
            or not isinstance(payload.get("binding"), dict)):
        return None
    return {
        "evidence_id": node.id,
        "evidence_digest": node.digest,
        "dossier": dict(payload),
    }


def repository_impact_dossiers(
    graph: Graph, repository: dict, *, limit: int = 100_000,
) -> dict:
    """Find current repository dossiers without treating stale facts as scope.

    Evidence ids provide a stable newest-first ordering when several producers
    recorded the same base-bound observation. Same-repository stale candidates
    remain separately visible so the existing impact preflight can name their
    freshness failure, but they are never returned as matches.
    """
    expected = _repository_impact_binding(repository)
    matching, stale = [], []
    for node in graph.impact_dossier_nodes(expected["repository_identity"], limit=limit):
        envelope = _impact_dossier_envelope(node)
        if envelope is None:
            continue
        binding = envelope["dossier"]["binding"]
        actual = {key: binding.get(key) for key in expected}
        if actual == expected and all(expected.values()):
            matching.append(envelope)
        elif (expected["repository_identity"] is not None
              and actual["repository_identity"] ==
              expected["repository_identity"]):
            stale.append(envelope)
    key = lambda item: str(item["evidence_id"])
    matching.sort(key=key, reverse=True)
    stale.sort(key=key, reverse=True)
    return {"matching": matching, "stale": stale}


def _dossier_reference(envelope: dict, path: str, exact: object) -> dict:
    return {
        "evidence_id": envelope["evidence_id"],
        "dossier_digest": envelope["dossier"].get("dossier_digest"),
        "dossier_path": path,
        "exact_ref": exact,
    }


def _path_facts(envelope: dict) -> tuple[list[dict], list[dict]]:
    layers = envelope["dossier"].get("layers") or {}
    source = (layers.get("source_consumers") or {}).get("facts") or {}
    found: dict[str, dict] = {}
    for key in ("changed_source_paths", "affected_source_paths"):
        values = source.get(key) or []
        for index, value in enumerate(values):
            if isinstance(value, str) and value:
                found.setdefault(value, {
                    "path": value,
                    "reference": _dossier_reference(
                        envelope,
                        f"$.layers.source_consumers.facts.{key}[{index}]",
                        value),
                })
    for index, value in enumerate(source.get("consumers") or []):
        if not isinstance(value, dict):
            continue
        path = value.get("path")
        if isinstance(path, str) and path:
            found.setdefault(path, {
                "path": path,
                "reference": _dossier_reference(
                    envelope,
                    f"$.layers.source_consumers.facts.consumers[{index}].path",
                    path),
            })
    affected = [found[path] for path in sorted(found)]
    build = [item for item in affected if (
        Path(item["path"]).name in _BUILD_PATH_NAMES
        or any(marker in item["path"].lower()
               for marker in _BUILD_PATH_MARKERS)
    )]
    return affected, build


def _test_facts(
    envelope: dict, repo_root: str,
) -> tuple[list[dict], list[dict], list[dict]]:
    layers = envelope["dossier"].get("layers") or {}
    facts = (layers.get("test_coverage") or {}).get("facts") or {}
    try:
        registered = verification_preflight.static_facts \
            .gate_registered_modules(repo_root) or frozenset()
    except Exception:
        registered = frozenset()
    try:
        hazardous = verification_preflight.hazardous_test_modules(repo_root)
    except Exception:
        hazardous = frozenset()
    covering, suggestions, uncertainties = [], [], []
    for index, value in enumerate(facts.get("affected_tests") or []):
        if not isinstance(value, str) or not value:
            continue
        reference = _dossier_reference(
            envelope,
            f"$.layers.test_coverage.facts.affected_tests[{index}]", value)
        item = {"path": value, "reference": reference}
        covering.append(item)
        path = Path(value)
        module = path.stem if path.parent.as_posix() == "tests" else None
        if module is None or module not in registered:
            uncertainties.append({
                "kind": "unregistered_test_lane", "test_path": value,
                "reference": reference, "deploy_gate_deferral": True,
            })
        elif module in hazardous:
            uncertainties.append({
                "kind": "hazardous_test_lane", "test_path": value,
                "reference": reference, "deploy_gate_deferral": True,
            })
        else:
            suggestions.append({
                "argv": ["python3", "-m", "unittest", f"tests.{module}", "-v"],
                "test_path": value, "reference": reference,
            })
    for index, value in enumerate(facts.get("uncovered_source_facts") or []):
        uncertainties.append({
            "kind": "missing_test_coverage", "detail": value,
            "reference": _dossier_reference(
                envelope,
                f"$.layers.test_coverage.facts.uncovered_source_facts[{index}]",
                value),
            "deploy_gate_deferral": True,
        })
    return covering, suggestions, uncertainties


def _impact_uncertainties(envelope: dict) -> tuple[list[dict], bool]:
    uncertainties, truncated = [], False
    layers = envelope["dossier"].get("layers") or {}
    for layer_name in sorted(layers):
        layer = layers[layer_name]
        if not isinstance(layer, dict):
            continue
        for index, value in enumerate(layer.get("unsupported_regions") or []):
            kind = (str(value.get("kind") or "unsupported_region")
                    if isinstance(value, dict) else "unsupported_region")
            uncertainties.append({
                "kind": kind, "detail": value,
                "reference": _dossier_reference(
                    envelope,
                    f"$.layers.{layer_name}.unsupported_regions[{index}]",
                    value),
                "deploy_gate_deferral": True,
            })
        if layer.get("truncated") is True:
            truncated = True
            detail = layer.get("truncation") or {}
            uncertainties.append({
                "kind": "truncated_impact", "layer": layer_name,
                "detail": detail,
                "reference": _dossier_reference(
                    envelope, f"$.layers.{layer_name}.truncation", detail),
                "deploy_gate_deferral": True,
            })
    return uncertainties, truncated


def planning_impact_snapshot(
    graph: Graph | None, repository: dict, *, repo_root: str | None = None,
) -> dict:
    """Return the deterministic, base-bound impact guidance for one turn."""
    if graph is None:
        lookup, impact_failure = None, {
            "status": "absent", "reason": "graph_not_available"}
    else:
        lookup, impact_failure = _read_planning_advisory(
            lambda: repository_impact_dossiers(graph, repository),
            (GraphError, ReviewLensError))
    if lookup is None:
        lookup = {"matching": [], "stale": []}
    selected = lookup["matching"][0] if lookup["matching"] else None
    selected_meta = ({
        key: selected[key] for key in ("evidence_id", "evidence_digest")
    } if selected else None)
    if selected_meta is not None:
        selected_meta["dossier_digest"] = selected["dossier"].get(
            "dossier_digest")
    affected: list[dict] = []
    build: list[dict] = []
    covering: list[dict] = []
    suggestions: list[dict] = []
    uncertainties: list[dict] = []
    truncated = False
    if selected is not None:
        affected, build = _path_facts(selected)
        covering, suggestions, test_uncertainties = _test_facts(
            selected, str(repo_root or repository.get("root") or ""))
        impact_uncertainties, truncated = _impact_uncertainties(selected)
        uncertainties = test_uncertainties + impact_uncertainties
    elif impact_failure is None:
        uncertainties.append({
            "kind": "impact_dossier_not_found",
            "repository_binding": _repository_impact_binding(repository),
            "deploy_gate_deferral": True,
        })
    else:
        uncertainties.append({
            "kind": "impact_dossier_unknown",
            "reason": impact_failure["reason"],
            "deploy_gate_deferral": True,
        })
    matching_meta = []
    for item in lookup["matching"]:
        matching_meta.append({
            "evidence_id": item["evidence_id"],
            "evidence_digest": item["evidence_digest"],
            "dossier_digest": item["dossier"].get("dossier_digest"),
        })
    freshness = selected or (lookup["stale"][0] if lookup["stale"] else None)
    preflight_findings = []
    if freshness is not None:
        preflight_findings = verification_preflight.check_impact_dossier({
            "repository": dict(repository), "impact_dossier": freshness,
        })
    architecture_root = Path(repo_root or repository.get("root") or "")
    if (architecture_root / ".git").exists():
        architecture_projection, architecture_failure = \
            _read_planning_advisory(
                lambda: build_architecture_projection(
                    architecture_root, repository),
                (ArchitectureContractError,))
    else:
        architecture_projection = None
        architecture_failure = {
            "status": "absent", "reason": "git_metadata_not_found"}
    impact_status = impact_failure or {
        "status": "present" if selected is not None else "absent",
        **({} if selected is not None else {
            "reason": "impact_dossier_not_found"}),
    }
    architecture_status = architecture_failure or {"status": "present"}
    snapshot = {
        "schema": "planning-impact.v1",
        "repository_binding": _repository_impact_binding(repository),
        "selected_dossier": selected_meta,
        "matching_dossiers": matching_meta,
        "freshness_candidate": (
            None if selected is not None or freshness is None else {
                "evidence_id": freshness["evidence_id"],
                "dossier_digest": freshness["dossier"].get("dossier_digest"),
            }),
        "affected_source_paths": affected,
        "build_or_migration_paths": build,
        "covering_tests": covering,
        "suggested_verification_commands": suggestions,
        "uncertainties": sorted(uncertainties, key=content_digest),
        "truncated": truncated,
        "deploy_gate_deferrals": sorted({
            str(item["kind"]) for item in uncertainties
            if item.get("deploy_gate_deferral") is True
        }),
        "impact_preflight_findings": preflight_findings,
        "architecture_projection": (
            store_projection(graph, architecture_projection)
            or architecture_projection),
        "advisory_sources": {
            "impact_dossier": impact_status,
            "architecture_projection": architecture_status,
        },
    }
    snapshot["snapshot_digest"] = content_digest(snapshot)
    # The selected envelope is deliberately separate from the digestible
    # snapshot: callers attach the canonical dossier under impact_dossier.
    snapshot["_selected_envelope"] = selected
    # The full projection stays available to this turn without a graph read;
    # the durable payload carries only the digest reference above.
    snapshot["_architecture_projection"] = architecture_projection
    return snapshot


def planning_impact_context(snapshot: dict, graph=None) -> str:
    public = {key: value for key, value in snapshot.items()
              if not key.startswith("_")}
    statuses = dict(public.pop("advisory_sources", {}) or {})
    architecture = snapshot.get("_architecture_projection")
    if architecture is None:
        architecture = resolve_projection(
            graph, public.pop("architecture_projection", None))
    else:
        public.pop("architecture_projection", None)

    def section(header: str, status: dict, evidence: object) -> str:
        lines = [header, f"Availability: {status.get('status', 'unknown')}"]
        if status.get("reason"):
            lines.append(f"Reason: {status['reason']}")
        if evidence is not None:
            bounded = _bounded_mission_body(evidence)
            lines.append("Evidence: " + json.dumps(
                bounded, ensure_ascii=False, separators=(",", ":"),
                sort_keys=True))
        return "\n".join(lines)

    return "\n\n".join([
        section(_IMPACT_CONTEXT_HEADER,
                dict(statuses.get("impact_dossier") or {}), public),
        section(_ARCHITECTURE_CONTEXT_HEADER,
                dict(statuses.get("architecture_projection") or {}),
                architecture),
    ])


#: claude says "No conversation found"; codex says "thread/resume failed: no rollout
#: found for thread id" (G1AW57 reply, 2026-10-14).
_THREAD_LOST_MARKERS = ("no conversation found", "thread not found", "session not found", "unknown session",
                        "no rollout found for thread")


def _thread_lost(exc: OracleError) -> bool:
    """A resumed CLI session that does not exist on this host, or whose host
    stayed busy while another eligible host was free for a fresh session."""
    from .remote_turn import SESSION_HOST_BUSY
    if exc.code == SESSION_HOST_BUSY:
        return True
    text = f"{exc.code} {exc.detail}".lower()
    return exc.code in {"oracle.turn_failed", "oracle.transport_unavailable"} and any(
        marker in text for marker in _THREAD_LOST_MARKERS)


def _opening_replay(prompt: str, reply: str) -> str:
    """A conversation's first exchange, for a fresh session without the original thread."""
    return ("Earlier turns of this planning conversation (the original session is "
            "not available on this host; continue from here):\n[prompt] " + prompt[:40000]
            + "\n[oracle] " + str(reply or "")[:12000])


def _head_and_tail(text: str, limit: int) -> str:
    """``text`` within ``limit`` characters, keeping its start and its end."""
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n[... {len(text) - 2 * half} characters omitted ...]\n{text[-half:]}"


def _hops_replay(hops, earlier=None) -> str:
    """One look-then-decide effort so far, after ``earlier()`` (the conversation
    before it), for a fresh session when the original one is gone.

    A long prompt keeps its head and its tail: the first planning prompt ends
    with the request itself (planning_context puts the idea last), and cutting
    only its end dropped the Idea from every replay (2026-11-08, job 52b8d38b).
    """
    lines = [earlier() if earlier else (
        "Earlier turns of this planning conversation (the original session is "
        "not available on this host; continue from here):")]
    for index, (_, turn, prompt, _) in enumerate(hops):
        lines.append("[prompt] " + _head_and_tail(str(prompt), 40000 if index == 0 else 12000))
        lines.append("[oracle] " + _head_and_tail(str(turn.message or ""), 12000))
    return "\n".join(lines)


def _transcript_block(payload: dict) -> str:
    """The conversation so far, for a fresh session without the original thread."""
    lines = ["Earlier turns of this planning conversation (the original session is "
             "not available on this host; continue from here):"]
    for turn in payload.get("turns") or []:
        oracle = turn.get("role") == "oracle"
        lines.append(f"[{'oracle' if oracle else 'Brian'}] {str(turn.get('text') or '')[:4000]}")
        if oracle and turn.get("mission"):
            lines.append("[oracle proposal] " + json.dumps(
                _bounded_mission_body(turn["mission"]), sort_keys=True)[:12000])
    return "\n".join(lines)


def _owner_turn_text(conversation: Node) -> str:
    return "\n".join(
        str(turn.get("text") or "") for turn in conversation.payload.get("turns") or []
        if turn.get("role") != "oracle"
    )


def _prior_proposed_mission(payload: dict) -> dict | None:
    for turn in reversed(payload.get("turns") or []):
        mission = turn.get("mission") if isinstance(turn, dict) else None
        if (isinstance(mission, dict) and mission
                and turn.get("role") == "oracle"
                and turn.get("kind") == "proposal"):
            return mission
    return None


def _proposal_impact_snapshot(
    snapshot: dict, proposed: dict, *, owner_text: str, owner_authored: bool,
) -> dict:
    """Explain a proposal without mutating either scope or verification."""
    public = {key: value for key, value in snapshot.items()
              if not key.startswith("_") and key != "snapshot_digest"}
    path_support = {
        item["path"]: item["reference"] for item in
        public["affected_source_paths"] + public["build_or_migration_paths"]
    }
    command_support = {
        tuple(item["argv"]): item["reference"]
        for item in public["suggested_verification_commands"]
    }

    def explanation(item: object, reference: dict | None, explicit: bool) -> dict:
        if reference is not None:
            return {"item": item, "support": "impact_dossier",
                    "reference": reference}
        if owner_authored or explicit:
            return {
                "item": item, "support": "owner_override",
                "reason": "Valid owner-requested choice has no dossier support; impact scope was not expanded.",
            }
        return {
            "item": item, "support": "unsupported_impact",
            "reason": "Proposal item has no matching dossier evidence and remains visible for approval.",
        }

    paths = list(proposed.get("writable_paths") or [])
    commands = [list(argv) for argv in proposed.get("verification_commands") or []]
    exclusions = list(proposed.get("excluded_scope") or [])
    public["writable_path_explanations"] = [
        explanation(path, path_support.get(path), str(path) in owner_text)
        for path in paths
    ]
    public["verification_command_explanations"] = [
        explanation(argv, command_support.get(tuple(argv)),
                    " ".join(argv) in owner_text or json.dumps(argv) in owner_text)
        for argv in commands
    ]
    public["exclusion_explanations"] = [
        explanation(value, None, str(value) in owner_text)
        for value in exclusions
    ]
    public["owner_overrides"] = [
        item for key in ("writable_path_explanations",
                         "verification_command_explanations",
                         "exclusion_explanations")
        for item in public[key] if item["support"] == "owner_override"
    ]
    public["snapshot_digest"] = content_digest(public)
    return public


def _fallback_blast_radius(mission_payload: dict) -> dict:
    paths = list(mission_payload.get("writable_paths") or [])
    def links(values):
        return [{"path": value, "exact_ref": value} for value in values]
    protected, migrations, platforms = [], [], []
    for path in paths:
        surfaces = infer_changed_surfaces([path])
        if "security" in surfaces:
            protected.append(path)
        if ("migration" in surfaces or any(marker in path.lower() for marker in
                ("deploy", "release", "docker", "kubernetes", "terraform",
                 "helm", ".github/workflows/", "/ci/"))):
            migrations.append(path)
        if "ui" in surfaces:
            platforms.append(path)
    proof = [" ".join(argv) for argv in
             mission_payload.get("verification_commands") or []]
    return {
        "dossier_identity": None, "dossier_digest": None,
        "freshness": {"status": "not_supplied", "problems": []},
        "support_limits": [{
            "layer": "changed_paths", "truncated": False,
            "unsupported_count": 1,
            "support": "changed paths do not establish downstream consumers",
        }],
        "impact_evidence_may_be_incomplete": True,
        "groups": {
            "affected_consumers": {"items": [], "evidence_links": []},
            "protected_boundaries": {
                "items": protected, "evidence_links": links(protected)},
            "migrations_and_deployment": {
                "items": migrations, "evidence_links": links(migrations)},
            "platform_surfaces": {
                "items": platforms, "evidence_links": links(platforms)},
            "unknown_regions": {
                "items": [{"kind": "impact_dossier_not_supplied"}],
                "evidence_links": [],
            },
            "required_proof": {"items": proof, "evidence_links": links(proof)},
        },
    }


def _lens_selection_pack(mission_payload: dict, graph=None) -> dict:
    risk_tier = str((mission_payload.get("routing") or {}).get("risk_tier")
                    or evidence_risk_tier(
                        mission_payload.get("repository") or {},
                        list(mission_payload.get("writable_paths") or [])))
    dossier = mission_payload.get("impact_dossier")
    planning_impact = mission_payload.get("planning_impact")
    architecture_projection = resolve_projection(
        graph, planning_impact.get("architecture_projection")
        if isinstance(planning_impact, dict) else None)
    try:
        selected = select_lenses(
            risk_tier,
            None if dossier is not None else list(
                mission_payload.get("writable_paths") or []),
            impact_dossier=dossier if isinstance(dossier, dict) else None,
            repository=mission_payload.get("repository") or {},
            architecture_projection=(architecture_projection
                                     if isinstance(architecture_projection, dict)
                                     else None),
        )
        return selected.as_dict()
    except ReviewLensError as exc:
        return {
            "source": "impact_dossier",
            "selected_lens_ids": [],
            "lenses": [{
                "lens_id": lens.id, "included": False,
                "reason": f"omitted: impact dossier cannot support selection ({exc})",
                "evidence_references": [],
            } for lens in LENSES],
        }


def _evidence_pack(mission_payload: dict, *, chain_healthy: bool = False,
                   graph=None, integrity_claim: dict | None = None) -> dict:
    """Decision-ready summary of what the mission may touch and what it
    promises — the blast radius half of the approval card."""
    claim = (dict(integrity_claim) if integrity_claim is not None
             else evidence_claim(chain_healthy=chain_healthy))
    from ..criterion_proof import requirements
    repo = mission_payload.get("repository") or {}
    limits = mission_payload.get("limits") or {}
    from ..mission_contract import mission_contract
    contract = mission_contract(mission_payload)
    writable = list(contract.writable_paths)
    routing = mission_payload.get("routing") or {}
    containment = engine_claim(str(mission_payload.get("engine") or ""),
                               network=bool(mission_payload.get("network")))
    dossier = mission_payload.get("impact_dossier")
    try:
        impact = (project_impact_dossier(
            dossier, repository=repo) if isinstance(dossier, dict)
            else _fallback_blast_radius(mission_payload))
    except ReviewLensError as exc:
        impact = _fallback_blast_radius(mission_payload)
        impact["freshness"] = {
            "status": "unsupported", "problems": [str(exc)]}
    lens_selection = _lens_selection_pack(mission_payload, graph=graph)
    delivery = mission_payload.get("delivery") or {}
    decision_evidence = (mission_payload.get("routing_decision") or {}).get("evidence") or {}
    executable_settings = {
        "engine": mission_payload.get("engine"),
        "execution_effort": mission_payload.get("execution_effort"),
        "requested_host": mission_payload.get("execution_host"),
        "model": {"requested": decision_evidence.get("owner_model"),
                  "configured": mission_payload.get("model"), "provider_reported": "unknown"},
        "delivery": {"endpoint": delivery.get("endpoint", "pull_request"),
                     "integrate_upstream": delivery.get("integrate_upstream") is True},
    }
    return {
        "action": contract.goal[:200],
        "executable_settings": executable_settings,
        "expected_outcome": str(mission_payload.get("outcome") or "")[:400],
        "proof_requirements": requirements(mission_payload),
        "blast_radius": {
            "repository": repo.get("slug") or repo.get("root"),
            "writable_paths": writable,
            "excluded_count": len(mission_payload.get("excluded_scope") or []),
            "max_files": limits.get("max_files"),
            "max_diff_lines": limits.get("max_diff_lines"),
            "timeout_seconds": limits.get("timeout_seconds"),
            "engine": mission_payload.get("engine"),
            "network": bool(mission_payload.get("network")),
            "containment": containment,
            "evidence_claim": dict(claim),
            "impact_dossier": {
                "identity": impact["dossier_identity"],
                "digest": impact["dossier_digest"],
                "freshness": impact["freshness"],
                "support_limits": impact["support_limits"],
                "impact_evidence_may_be_incomplete": True,
            },
            **impact["groups"],
            "lens_selection": lens_selection,
        },
        "evidence_claim": dict(claim),
        "verification_commands": [
            " ".join(argv)
            for argv in contract.verification_commands
        ],
        "planning_impact": mission_payload.get("planning_impact"),
        "risk_tier": routing.get("risk_tier") or evidence_risk_tier(repo, writable),
        "routing": routing,
        "engine_mix": mission_engine_mix(mission_payload),
        "execution_role": mission_payload.get("execution_role"),
    }


_SPEC_SHAPE_HISTORY_MISSIONS = 500


def _spec_shape_history_rows(graph: Graph) -> tuple[list[dict], list[dict]]:
    """Mission and Run rows shaped like the approval-risk report's mart
    contract, read from live graph history — no new schema or storage.
    Final states come from the operational missions projection, the same
    authority the memory module reads."""
    missions = graph.nodes_of_type("Mission", limit=_SPEC_SHAPE_HISTORY_MISSIONS)
    state_rows = graph.mission_rows(mission_ids=[node.id for node in missions],
                                   limit=_SPEC_SHAPE_HISTORY_MISSIONS, tolerate_missing=True)
    states = {row["mission_id"]: str(row["state"] or "") for row in state_rows}
    mission_rows: list[dict] = []
    run_rows: list[dict] = []
    for mission in missions:
        # Superseded revisions are old versions of a mission already
        # represented by its head; counting them would double-weigh it.
        if graph.neighbors(mission.id, edge_type="supersedes", direction="in"):
            continue
        payload = mission.payload if isinstance(mission.payload, dict) else {}
        mission_rows.append({
            "mission_id": mission.id,
            "final_state": states.get(mission.id, ""),
            "payload_json": payload,
        })
        for _, run in graph.neighbors(
                mission.id, edge_type="executed_as", direction="out"):
            if run.type != "Run":
                continue
            usage = run_usage_head(graph, run)
            run_rows.append({
                "mission_id": mission.id,
                "run_id": run.id,
                "prepared_candidate": bool(
                    run.payload.get("prepared_candidate")),
                "wall_time_seconds": (
                    usage.payload.get("wall_time_seconds")
                    if usage is not None else None),
            })
    return mission_rows, run_rows


def _spec_shape_pack(graph: Graph, mission_payload: dict, *,
                     fast_path: bool = False) -> dict:
    """Advisory spec-shape evidence for the approval card: this mission's
    bands plus the graph-measured settled history for those bands. A
    history failure (or fast mode) degrades to the explicit
    insufficient-history state; it never blocks a proposal or gates."""
    mission_rows: list[dict] = []
    run_rows: list[dict] = []
    if not fast_path:
        try:
            mission_rows, run_rows = _spec_shape_history_rows(graph)
        except Exception:
            mission_rows, run_rows = [], []
    return spec_shape_evidence(
        mission_payload, spec_shape_outcomes(mission_rows, run_rows))


# Trusted owner settings: the Mission fields only an authenticated owner
# spec (Planner.import_spec) may bind, and the Conversation payload keys
# that carry them. Successor replans inherit them through the supersedes
# chain; the Oracle's own output can never create this provenance.
_OWNER_SETTING_PAYLOAD_KEYS = {
    "model": "owner_execution_model",
    "execution_effort": "owner_execution_effort",
    "execution_host": "owner_execution_host",
    "integrate_upstream": "owner_integrate_upstream",
}


def _owner_spec_ancestor(graph, conversation):
    """The owner-spec Conversation rooting this supersedes chain, or None.

    A reply chain's head is rewritten on every turn, so trust anchors on
    the unbroken line back to the authenticated owner-spec root — the same
    lineage rule _owner_execution_model always applied to the model field.
    """
    seen: set = set()
    while len(seen) < 1000:
        if conversation.payload.get("engine") == "owner_spec":
            return conversation
        if graph is None:
            return None
        node_id = conversation.id
        if node_id in seen:
            return None
        seen.add(node_id)
        previous = [node for _, node in graph.neighbors(node_id, edge_type="supersedes")
                    if node.type == "Conversation"]
        if len(previous) != 1:
            return None
        conversation = previous[0]
    return None


def _retained_planning_contracts(graph, conversation):
    """Independent typed constraints, or None when lineage is unobservable."""
    contracts, seen, predecessor = [], set(), False
    while conversation.id not in seen and len(seen) < 1000:
        seen.add(conversation.id)
        proposals = [node for _, node in graph.neighbors(conversation.id, edge_type="proposes")
                     if node.type == "Mission"]
        if len(proposals) > 1:
            return None
        if proposals and not predecessor:
            contracts.append(dict(proposals[0].payload))
            predecessor = True
        if conversation.payload.get("engine") == "owner_spec":
            authored = [row for row in conversation.payload.get("turns", [])
                        if row.get("kind") == "owner_spec" and row.get("role") != "oracle"]
            try:
                body = json.loads(authored[0]["text"]) if len(authored) == 1 else None
            except (ValueError, TypeError, KeyError):
                return None
            if not isinstance(body, dict):
                return None
            contracts.append(body)
        parents = [node for _, node in graph.neighbors(conversation.id, edge_type="supersedes")
                   if node.type == "Conversation"]
        if not parents:
            origins = [node for _, node in graph.neighbors(conversation.id, edge_type="derived_from")
                       if node.type == "Idea"]
            return tuple(contracts) if len(origins) == 1 else None
        if len(parents) != 1:
            return None
        conversation = parents[0]
    return None


#: Routing history reads each mission's whole bundle (about 127 queries), and
#: the engine score halves a mission's weight every 14 days. The most recent
#: missions carry nearly all the weight, so planning reads only these.
ROUTING_HISTORY_MISSIONS = 300


def _recent_history(rows):
    """The ``ROUTING_HISTORY_MISSIONS`` most recently updated mission rows."""
    ordered = sorted(rows, key=lambda row: str(row.get("updated_at") or ""), reverse=True)
    return ordered[:ROUTING_HISTORY_MISSIONS]


def _routing_history(graph):
    """``(routing ledger, ledger rows, engine score rows)``: advisory routing history.

    Scoring history inline read every mission's bundle while the planning job
    waited; on the Fly core one job spent 43 minutes there. Planning uses the
    background scoreboard's last completed report and plans without history
    until one exists.
    """
    try:
        report, _observation = graph.database.scoreboard_observations.observe(graph)
    except Exception:
        report = None
    report = report or {}
    ledger = report.get("routing_ledger") or {}
    return ledger, list(ledger.get("rows") or []), list(report.get("engine_score_rows") or [])


def _trusted_owner_settings(graph, conversation) -> dict:
    """Owner settings with authenticated provenance, keyed by Mission field.

    A setting counts only when the owner-spec ancestor recorded it AND this
    conversation still carries the identical value (reply() forwards the
    payload wholesale, so a mismatch means a mid-chain forgery attempt).
    Omission stays omission; an explicit false stays false.
    """
    if not any(conversation.payload.get(key) is not None for key in _OWNER_SETTING_PAYLOAD_KEYS.values()):
        return {}
    ancestor = _owner_spec_ancestor(graph, conversation)
    if ancestor is None:
        return {}
    settings = {}
    for field, key in _OWNER_SETTING_PAYLOAD_KEYS.items():
        value = ancestor.payload.get(key)
        if field != "model" and value is not None and conversation.payload.get(key) != value:
            raise _owner_setting_untrusted(field, conversation.payload.get(key))
        if value is not None and conversation.payload.get(key) == value:
            settings[field] = value
    return settings


def _owner_execution_model(graph, conversation):
    """Only an actual owner-spec ancestor can bind the retained model choice."""
    return _trusted_owner_settings(graph, conversation).get("model")


_OWNER_SETTING_ACTIONS = {
    "routing.owner_setting_untrusted": (
        "submit the setting through an authenticated owner spec; "
        "planning output cannot grant it"),
    "routing.owner_setting_conflict": (
        "reply naming the new value to change the retained setting, "
        "or resubmit the owner spec"),
    "routing.owner_setting_invalid": "resubmit the spec with a supported value",
}


def _owner_setting_error(
    code: str, field: str, requested: object, **extra: object,
) -> MissionError:
    """A typed owner-setting rejection: field, values, owner action."""
    return MissionError(code, {
        "field": field, "requested": requested, **extra,
        "owner_action": _OWNER_SETTING_ACTIONS[code],
    })


def _owner_setting_untrusted(field: str, requested: object) -> MissionError:
    """An Oracle turn claimed an owner-only setting without provenance."""
    return _owner_setting_error(
        "routing.owner_setting_untrusted", field, requested)


def _owner_setting_conflict(
    field: str, requested: object, conflicting: object,
) -> MissionError:
    """A proposal contradicts a retained owner setting; never substitute."""
    return _owner_setting_error(
        "routing.owner_setting_conflict", field, requested,
        conflicting=conflicting)


def _owner_setting_invalid(
    field: str, requested: object, constraint: str,
) -> MissionError:
    """An owner setting no supported value can satisfy."""
    return _owner_setting_error(
        "routing.owner_setting_invalid", field, requested,
        constraint=constraint)


def _effort_not_honored(resolution, requested, reason):
    return MissionError("routing.execution_effort_not_honored", {
        "engine": resolution["engine"], "field": "execution_effort",
        "requested": requested, "reason": reason,
        "selected_effort": resolution["execution_effort"],
        "remedy": "Omit execution_effort to use the recorded routing default, or select an engine that supports the requested effort."})


def _planning_effort(proposed, resolution, policy, owner_settings, owner_spec):
    """The explicit effort to honor and the executable effort, or the
    canonical routing refusal.

    Only the owner-spec conversation's own proposal is the owner's spec. A
    reply further down its chain is model output: the owner's effort reaches
    it only as an authenticated owner setting, so a supplied effort there
    must echo routing and grants no owner authority (tests.test_submit_spec).
    """
    reply_effort = proposed.get("execution_effort")
    effort = owner_settings.get("execution_effort", reply_effort)
    for row in spec_gate.execution_request_findings(
            {"execution_effort": effort}, engine=resolution["engine"], policy=policy):
        raise _effort_not_honored(resolution, effort, row["evidence"]["reason"])
    if not owner_spec and "execution_effort" not in owner_settings and reply_effort is not None:
        if reply_effort != resolution["execution_effort"]:
            raise _effort_not_honored(resolution, reply_effort,
                "supplied effort cannot override routing without owner authority")
        effort = None
    return effort, resolution["execution_effort"] if effort is None else effort


def _resolve_planning_execution(proposed, resolution, policy, owner_settings, text, *, owner_spec):
    """Validate explicit reply settings before projecting the routing record."""
    claimed = (proposed.get("delivery") or {}).get("integrate_upstream")
    if (claimed is not None and "integrate_upstream" in owner_settings
            and claimed != owner_settings["integrate_upstream"]):
        # A contradicted owner setting is the typed conflict the owner acts on.
        raise _owner_setting_conflict(
            "delivery.integrate_upstream", claimed, owner_settings["integrate_upstream"])
    effort, executable_effort = _planning_effort(
        proposed, resolution, policy, owner_settings, owner_spec)
    claims = {**proposed, "execution_effort": effort}
    findings = spec_gate.execution_request_findings(
        claims, engine=resolution["engine"], policy=policy, owner_settings=owner_settings)
    model = proposed.get("execution_model")
    retained_model = owner_settings.get("model")
    if model is not None and retained_model is not None and model != retained_model:
        findings.append(spec_gate._execution_conflict("execution_model", model,
            "conflicts with authenticated owner model", retained_model))
    configured = resolution["model"] if model is None else model
    delivery = {**dict(proposed.get("delivery") or {})}
    if "integrate_upstream" in owner_settings:
        delivery["integrate_upstream"] = owner_settings["integrate_upstream"]
    findings.extend(spec_gate.delivery_request_findings(delivery))
    findings.extend(spec_gate.execution_prose_findings(
        {**proposed, "model": configured, "execution_effort": executable_effort},
        policy=policy, text=text))
    if findings:
        raise OracleError("oracle.spec_readiness_blocked", {"checks": findings})
    proposed.pop("execution_model", None)
    if model is not None:
        resolution["model"] = resolve_execution_model(resolution["engine"], model)
        resolution["evidence"]["requested_model"] = model
    return ({"requested_model": model} if model is not None else {}), effort




SCHEMA_REPAIR_PROMPT = """Your previous reply was rejected before anyone \
read it: it did not match the planning turn schema at {field} (observed \
{observed}, expected {expected}). {missing_field}Resend the same decision as one JSON object \
that matches the schema exactly, with every top-level field present: "kind" \
(one of {kinds}), "text", "requirements", "groups", "follow_ups", "sense" \
(null unless kind is sense) and "mission" (null unless kind is proposal). Do not \
change what you decided; only make the envelope valid."""


def _schema_repair_turn(detail) -> dict | None:
    """The run_turn overrides for one repair hop, or None when the rejected
    reply names no provider thread to resume."""
    if not isinstance(detail, dict) or not detail.get("thread_id"):
        return None
    return {
        "thread_id": str(detail["thread_id"]),
        "prompt": SCHEMA_REPAIR_PROMPT.format(
            field=detail.get("field", "$"),
            observed=json.dumps(detail.get("observed")),
            expected=json.dumps(detail.get("expected")),
            missing_field=(f"The required field {detail.get('field', '$')} is missing. "
                           if detail.get("observed") == "missing" else ""),
            kinds=", ".join(TURN_SCHEMA["properties"]["kind"]["enum"])),
    }


def _bounded_readiness_checks(checks) -> list[dict]:
    """The blocking readiness checks a correction turn was shown, bounded for
    the event record so a refused correction can be diagnosed from outside
    (2026-10-27: four E30 replans were refused and nothing readable said
    which check started the rewrite)."""
    bounded = []
    for check in checks or []:
        if not isinstance(check, dict):
            continue
        evidence = check.get("evidence")
        findings = evidence.get("findings") if isinstance(evidence, dict) else evidence
        row = {key: check.get(key) for key in ("id", "status", "severity", "remedy")}
        if isinstance(findings, list):
            row["findings"] = [
                {str(key): (value[:2000] if isinstance(value, str) else value)
                 for key, value in item.items()} if isinstance(item, dict) else str(item)[:2000]
                for item in findings[:25]]
        bounded.append(row)
    return bounded


class Planner:
    def __init__(self, graph: Graph, transports: dict[str, OracleTransport],
                 execution_engines=None, quota_fallback=None) -> None:
        self.graph = graph
        self.transports = transports
        # EngineChoices keeps the service's reasons for every engine left out.
        self.execution_engines = (execution_engines if isinstance(execution_engines, EngineChoices)
                                  else set(execution_engines or transports))
        # Service callback for a provider quota refusal of a starting turn:
        # (engine, error, attempted) -> fallback dict, None (not quota), or
        # a raised typed quota error. None disables substitution.
        self.quota_fallback = quota_fallback

    # -- public ------------------------------------------------------------
    def probe_planning_schema(self, engine: str):
        """Run one disposable real turn against the planning reply schema.

        The temporary empty workdir and fresh thread keep this capability
        probe independent of repositories and planning graph artifacts.  The
        normal turn seam remains authoritative for recording only a
        schema-valid pass or ``oracle.reply_schema_invalid`` failure.
        """
        transport = self._transport(engine)
        prompt = (
            "Agent OS planning-schema capability probe. Return one minimal "
            "JSON response matching the supplied schema. Do not inspect or "
            "change any repository."
        )
        with tempfile.TemporaryDirectory(
                prefix="agentos-planning-schema-probe-") as tmp:
            return self._turn(
                transport, prompt=prompt, workdir=Path(tmp))

    def start(
        self, *, idea_text: str, repo_root: str, engine: str = "codex",
        actor: str = "brian", stream_path: Path | None = None,
        source_idea: Node | None = None,
        work_binding: dict | None = None,
        role: str | None = None,
        planning_job_id: str | None = None,
        execution_engine: str | None = None,
        review_engine: str | None = None,
        planning_snapshot: dict | None = None,
        refresh_planning_snapshot: bool = False,
    ) -> dict:
        recovered = self.completed_job(planning_job_id)
        if recovered is not None:
            return recovered
        # Resolve before repository observation and, critically, before an
        # Oracle turn can be spent.
        selected_role = snapshot_role(role, phase="execution")
        mix_request = engine_mix_request(
            planning=engine, execution=execution_engine, review=review_engine)
        transport = self._transport(engine)
        if planning_snapshot:
            if refresh_planning_snapshot:
                # Retry-only: the jobs layer sets this after a base_freshness
                # readiness block so the retried turn observes, digests, and
                # binds against the current origin/main. First attempts and
                # other retries keep the supplied pin untouched.
                planning_snapshot = self._refresh_stale_planning_snapshot(
                    planning_snapshot, canonical_root=repo_root)
            repository, planning_root = self._bound_snapshot(
                planning_snapshot, canonical_root=repo_root)
        else:
            repository = observe_repository(Path(repo_root).expanduser())
            planning_root = Path(repository["root"])
        impact_snapshot = planning_impact_snapshot(
            self.graph, repository, repo_root=str(planning_root))
        impact_dossier = impact_snapshot.pop("_selected_envelope", None)
        impact_block = planning_impact_context(impact_snapshot, graph=self.graph)
        gate_obligations = planning_gate_obligations(
            planning_root, proposal=idea_text,
            impact_dossier=impact_dossier)
        gate_obligations_block = planning_gate_obligations_context(
            gate_obligations)
        dry_run = verification_dry_run(planning_root, repository)
        self.graph.put_node("Event", dry_run_event(
            dry_run, engine=engine, repo_root=str(repository.get("root"))),
            {"creator": "oracle", "model": engine})
        dry_run_block = dry_run_context(dry_run)
        existing_idea = next((node for node in self.graph.planning_job_nodes("Idea", planning_job_id)
                             if node.payload.get("status") != "planning"), None) if planning_job_id else None
        idea = source_idea or existing_idea or self.graph.put_node(
            "Idea", {"text": idea_text, "repository": repository},
            {"creator": actor, **({"planning_job": planning_job_id}
                                   if planning_job_id else {})},
        )
        # Prior failures and settled decisions travel with the prompt: the
        # Oracle plans knowing what already broke here. The closest past
        # missions join them pre-turn, so already-delivered work is seen
        # BEFORE proposing, not only on the approval card after. `reply`
        # deliberately does not repeat them — the started thread already
        # carries them.
        memory_selection = memory_context_selection(
            self.graph, repository, idea_text=idea_text)
        prior_art_selection = prior_art_context_selection(
            self.graph, idea_text, repository)
        memory_block = str(memory_selection["text"])
        prior_art_block = str(prior_art_selection["text"])
        # The verification rules the approval preflight will enforce travel
        # WITH the prompt: four specs in one week named supervisor-spawning
        # or discovery lanes and died at oracle.spec_readiness_blocked
        # because the hazard inventory lived only in the gate.
        verification_rules_block = verification_rules_context(
            str(planning_root), repository.get("slug"))
        # The envelope rules travel the same way: the 2026-08-20 discards
        # (45-file spec, two-cluster bundle, three ios-proof writable_paths)
        # happened because the envelope lived only in operator review.
        envelope_rules_block = envelope_rules_context(repository.get("slug"))
        planning_failure = self._latest_planning_failure(idea)
        # Prompt-only: the digest is a planning hint, deliberately NOT added to
        # `repository`, which is approval-digest-bound and copied onto every
        # Idea, Conversation and Mission node.
        try:
            digest = repository_digest(
                planning_root, str(repository.get("base_commit") or ""),
                repository.get("slug"))
        except (OSError, ValueError, subprocess.SubprocessError):
            digest = {}
        effort = classify_oracle_effort(idea_text, digest)
        from ..planning_context import build as build_context
        ledger_fields = idea_requirements.idea_fields(source_idea.payload if source_idea else {})
        idea_prompt = idea_text + ("\n\n" + idea_requirements.prompt_block(
            ledger_fields["requirements"], ledger_fields["delivered_requirements"],
            [item["id"] for item in ledger_fields.get("deferred_requirements", ())])
            if ledger_fields else "")
        if source_idea is not None and "project" in (source_idea.payload.get("tags") or []):
            idea_prompt += ("\n\nThis idea is a project brief. Plan the whole project: "
                            'reply kind="project_plan".')
        prompt, context = build_context(
            preamble=_PREAMBLE, repository=repository, digest=digest,
            role=selected_role, memory=memory_selection, prior_art=prior_art_selection,
            verification=verification_rules_block, envelope=envelope_rules_block,
            impact=impact_block, obligations=gate_obligations_block, dry_run=dry_run_block,
            failure=_planning_failure_block(planning_failure),
            competing=self._competing_work_context(repository), idea=idea_prompt)
        attempted: list[str] = []
        planning_fallback = None
        while True:
            try:
                check_conversation = SimpleNamespace(id="", payload={
                    "repository": repository, "engine": engine,
                    "execution_role": selected_role, "engine_mix": mix_request,
                    "available_execution_engines": sorted(self.execution_engines),
                    "work_binding": work_binding,
                    "planning_snapshot": planning_snapshot,
                    "planning_impact": impact_snapshot,
                    "planning_impact_dossier": impact_dossier,
                    "planning_verification_dry_run": dry_run,
                    "turns": [{"role": actor, "text": idea_text}],
                    **ledger_fields,
                })
                parsed, turn, oracle_turns, observations = (
                    self._look_then_decide(
                        transport, prompt=prompt, template=PREAMBLE_TEMPLATE,
                        planning_root=planning_root, engine=engine,
                        check_conversation=check_conversation,
                        context_ref=context,
                        planning_job_id=planning_job_id,
                        workdir=planning_root, stream_path=stream_path,
                        reasoning_effort=effort["effort"]))
                break
            except OracleError as exc:
                attempted.append(engine)
                if self.quota_fallback is None:
                    raise
                # At most one substitution: a second quota refusal raises
                # the typed quota error from the callback.
                choice = self.quota_fallback(
                    engine, exc, tuple(attempted),
                    may_substitute=planning_fallback is None)
                if choice is None:
                    raise
                planning_fallback = dict(choice)
                engine = str(choice["engine"])
                transport = self._transport(engine)
                mix_request = {**mix_request, "planning": engine}
        if (parsed["kind"] == "message" and not observations
                and transport.engine_id in LOOK_BEFORE_ASKING_ENGINES):
            # The mechanical rule: a question batch that looked at nothing
            # gets one correction hop. Whatever it answers then stands.
            parsed, turn, hops, _ = self._look_then_decide(
                transport, prompt=_LOOK_BEFORE_ASKING_PROMPT,
                template=LOOK_BEFORE_ASKING_TEMPLATE,
                planning_root=planning_root, engine=engine,
                check_conversation=check_conversation,
                planning_job_id=planning_job_id, thread_id=turn.thread_id,
                earlier=lambda: _hops_replay(oracle_turns),
                workdir=planning_root, stream_path=stream_path,
                reasoning_effort=effort["effort"])
            oracle_turns.extend(hops)
        interview = None
        if parsed["kind"] == "message":
            original_batch = parsed.get("text", "")
            try:
                batch = _interview_question_batch(original_batch)
            except OracleError as exc:
                if (transport.engine_id != "grok"
                        or exc.code != "oracle.interview_invalid"):
                    raise
                turn = self._turn(
                    transport, prompt=_GROK_INTERVIEW_CORRECTION_PROMPT,
                    workdir=planning_root, thread_id=turn.thread_id,
                    stream_path=stream_path,
                    reasoning_effort=effort["effort"])
                parsed = self._parse(turn.message)
                oracle_turns.append((
                    parsed, turn, _GROK_INTERVIEW_CORRECTION_PROMPT,
                    assembled_ref(
                        GROK_INTERVIEW_CORRECTION_TEMPLATE,
                        _GROK_INTERVIEW_CORRECTION_PROMPT)))
                if parsed["kind"] == "message":
                    parsed["text"] = _interview_question_batch(
                        parsed.get("text", ""))
                batch = parsed.get("text", "")
            if parsed["kind"] == "message":
                parsed["text"] = batch
                interview = {"question_batch": batch, "owner_answer": None}
        quota_observation = _turn_quota_signal(engine, turn.message)
        recorded_turns = [
            {"role": "oracle", "text": item.get("text", ""),
             "kind": item["kind"], "at": utc_now(),
             "mission": _bounded_mission_body(item.get("mission")),
             "tokens": provider_turn.tokens,
             "usage": oracle_turn_usage(provider_turn),
             "reasoning_effort": effort["effort"],
             "reasoning_effort_evidence": effort["evidence"],
             "prompt": turn_prompt, "prompt_ref": prompt_ref}
            for item, provider_turn, turn_prompt, prompt_ref in oracle_turns
        ]
        conversation = self.graph.put_node(
            "Conversation",
            {
                "engine": engine, "thread_id": turn.thread_id,
                "repository": repository,
                **({"follow_ups": parsed["follow_ups"]}
                   if parsed.get("follow_ups") is not None else {}),
                **idea_requirements.conversation_fields(ledger_fields, parsed),
                **({"planning_fallback": planning_fallback}
                   if planning_fallback else {}),
                "execution_role": selected_role,
                "available_execution_engines": sorted(self.execution_engines),
                # The authoritative requested mix travels with the thread, so
                # a proposal reached through any number of replies is
                # canonicalized against Brian's original selections.
                "engine_mix": mix_request,
                **({"work_binding": dict(work_binding)}
                   if work_binding else {}),
                **({"planning_snapshot": dict(planning_snapshot)}
                   if planning_snapshot else {}),
                "planning_impact": impact_snapshot,
                "planning_gate_obligations": gate_obligations,
                "planning_verification_dry_run": dry_run,
                **({"planning_impact_dossier": impact_dossier}
                   if impact_dossier else {}),
                **({"planning_interview": interview} if interview else {}),
                "planning_context_selection": {
                    "schema": PLANNING_CONTEXT_SELECTION_SCHEMA,
                    "memory": {
                        key: memory_selection[key] for key in (
                            "memory_ids", "candidate_count",
                            "eligible_count", "method")
                    },
                    "prior_art": {
                        key: prior_art_selection[key]
                        for key in ("mission_ids", "method")
                    },
                },
                "turns": [
                    {"role": actor, "text": idea_text, "at": utc_now()},
                    # What the Oracle was actually told: prompts include
                    # call-time state no replay can rebuild. A corrected Grok
                    # start retains both provider turns and their provenance.
                    *recorded_turns,
                ],
            },
            {"creator": "oracle", "model": engine, "engine_mix": mix_request,
             **({"planning_job": planning_job_id} if planning_job_id else {})},
        )
        self.graph.put_edge(conversation.id, idea.id, "derived_from")
        opening, answer = prompt, turn.message
        view = self._advance(conversation, parsed, idea=idea,
                             retained_contracts=(),
                             planning_job_id=planning_job_id,
                             quota_observation=quota_observation,
                             correction=lambda correction_prompt: self._resume_turn(
                                 transport, prompt=correction_prompt,
                                 conversation_id=conversation.id, planning_job_id=planning_job_id,
                                 thread_id=turn.thread_id,
                                 replay=lambda: _opening_replay(opening, answer),
                                 workdir=planning_root, stream_path=stream_path,
                                 reasoning_effort=effort["effort"]).message)
        if planning_fallback:
            view = {**view, "planning_fallback": planning_fallback}
        return view

    def import_spec(
        self, *, spec: dict, repo_root: str, actor: str = "brian",
        role: str | None = None,
        execution_engine: str | None = None,
        review_engine: str | None = None,
        origin_idea: Node | None = None,
        work_binding: dict | None = None,
    ) -> dict:
        """Owner-authored spec to SPEC_READY without an Oracle turn.

        The caller supplies the complete mission body; Agent OS still
        supplies every fact it never trusts a caller for: repository
        identity comes from observation, canonicalization and validation
        are the same code the Oracle's own proposals pass through, and
        approval still binds the digest. Fast-lane addition, owner
        decision 2026-07-30.
        """
        selected_role = snapshot_role(role, phase="execution")
        mix_request = engine_mix_request(
            planning="owner_spec", execution=execution_engine,
            review=review_engine)
        owner_model = spec.get("model")
        for forged_key in _OWNER_SETTING_PAYLOAD_KEYS.values():
            if forged_key in spec:
                raise OracleError("routing.owner_model_untrusted"
                                  if forged_key == "owner_execution_model"
                                  else "routing.owner_setting_untrusted",
                                  forged_key)
        if owner_model is not None:
            directed_engine = execution_engine or spec.get("executor")
            try:
                resolve_execution_model(directed_engine, owner_model, owner=True)
            except RoutingPolicyError as exc:
                raise OracleError(str(exc)) from exc
            mix_request["execution"] = directed_engine
        # The remaining trusted owner settings: validated here, bound to the
        # conversation, and re-applied by canonicalization after any replan
        # or readiness correction. Omission stays omission; an explicit
        # false stays false; null is accepted only as a spelled-out omission
        # for effort/host, never for the delivery permission.
        owner_effort = spec.get("execution_effort")
        owner_host = spec.get("execution_host")
        invalid_setting = None
        if (owner_effort is not None
                and owner_effort not in EXECUTION_EFFORTS):
            invalid_setting = (
                "execution_effort", owner_effort,
                f"one of {list(EXECUTION_EFFORTS)}")
        elif (owner_host is not None
              and (not isinstance(owner_host, str) or not owner_host.strip())):
            invalid_setting = (
                "execution_host", owner_host, "a non-empty host name")
        if invalid_setting is not None:
            field, value, constraint = invalid_setting
            raise OracleError("routing.owner_setting_invalid", {
                "field": field, "requested": value, "constraint": constraint,
                "owner_action": _OWNER_SETTING_ACTIONS[
                    "routing.owner_setting_invalid"],
            })
        if owner_effort is not None and mix_request.get("execution") in UNSUPPORTED_EFFORT_ENGINES:
            raise OracleError("routing.execution_effort_not_honored", {
                "field": "execution_effort", "requested": owner_effort,
                "engine": mix_request["execution"],
                "remedy": "This engine has no configurable execution effort; omit the setting or select a supported engine."})
        spec_delivery = spec.get("delivery")
        declared_integrate = (
            isinstance(spec_delivery, dict)
            and "integrate_upstream" in spec_delivery)
        owner_integrate = (
            spec_delivery.get("integrate_upstream")
            if declared_integrate else None)
        if declared_integrate and type(owner_integrate) is not bool:
            raise OracleError("routing.owner_setting_invalid", {
                "field": "delivery.integrate_upstream",
                "requested": owner_integrate,
                "constraint": "true, false, or omitted; null grants nothing "
                              "and is not a payload value",
                "owner_action": _OWNER_SETTING_ACTIONS[
                    "routing.owner_setting_invalid"],
            })
        try:
            refresh_canonical_checkout(Path(repo_root).expanduser())
        except CanonicalCheckoutRefreshError as exc:
            raise OracleError(exc.code, exc.detail) from exc
        repository = observe_repository(Path(repo_root).expanduser())
        impact_snapshot = planning_impact_snapshot(
            self.graph, repository, repo_root=repository["root"])
        impact_dossier = impact_snapshot.pop("_selected_envelope", None)
        body = dict(spec)
        goal = str(body.get("goal") or "").strip()
        if not goal:
            raise OracleError("spec.goal_required")
        idea = origin_idea
        if idea is None:
            idea = self.graph.put_node(
                "Idea",
                {"text": goal, "repository": repository,
                 "status": "owner_spec"},
                {"creator": actor},
            )
        conversation = self.graph.put_node(
            "Conversation",
            {
                "engine": "owner_spec", "thread_id": None,
                "repository": repository,
                "execution_role": selected_role,
                "available_execution_engines": sorted(self.execution_engines),
                "engine_mix": mix_request,
                **({"owner_execution_model": owner_model}
                   if owner_model is not None else {}),
                **({"owner_execution_effort": owner_effort}
                   if owner_effort is not None else {}),
                **({"owner_execution_host": owner_host}
                   if owner_host is not None else {}),
                **({"owner_integrate_upstream": owner_integrate}
                   if owner_integrate is not None else {}),
                "planning_impact": impact_snapshot,
                **({"planning_impact_dossier": impact_dossier}
                   if impact_dossier else {}),
                **({"work_binding": dict(work_binding)}
                   if work_binding else {}),
                "turns": [
                    {"role": actor, "text": json.dumps(body, sort_keys=True),
                     "kind": "owner_spec", "at": utc_now()},
                ],
            },
            {"creator": actor},
        )
        self.graph.put_edge(conversation.id, idea.id, "derived_from")
        parsed = {
            "kind": "proposal", "mission": body,
            "text": str(body.get("why") or "owner-authored spec"),
        }
        return self._advance(conversation, parsed, idea=idea, retained_contracts=(body,))

    def reply(
        self, *, conversation_id: str, user_message: str,
        actor: str = "brian", stream_path: Path | None = None,
        planning_job_id: str | None = None,
        recovery_context: str | None = None,
    ) -> dict:
        recovered = self.completed_job(planning_job_id)
        if recovered is not None:
            return recovered
        conversation = self.graph.head_of(conversation_id)
        retained_contracts = _retained_planning_contracts(self.graph, conversation)
        payload = dict(conversation.payload)
        payload.pop("follow_ups", None)
        # Each reply names its own continuation: a gate reply by its job's
        # marker, an Executor starting-point reply by its text.
        payload.pop(spec_gate.RETAINED_REFERENCE, None)
        from ..gate_reissue import continuation_reference
        retained = continuation_reference(
            self.graph, conversation, planning_job_id=planning_job_id,
            texts=(user_message, recovery_context))
        if retained is not None:
            payload[spec_gate.RETAINED_REFERENCE] = retained
        engine = "codex" if payload["engine"] == "owner_spec" else str(payload["engine"])
        payload.update(engine=engine, engine_mix={**payload.get("engine_mix", {}), "planning": engine})
        transport = self._transport(engine)
        thread_id = payload.get("thread_id")
        planning_snapshot = payload.get("planning_snapshot")
        canonical_root = str(payload["repository"]["root"])
        superseded_root = None
        if isinstance(planning_snapshot, dict):
            previous_root = Path(
                str(planning_snapshot.get("snapshot_root") or "")).resolve()
            # A missing folder is rebuilt below; one that exists must still
            # be the clean pinned tree.
            bound = (self._bound_snapshot(
                planning_snapshot, canonical_root=canonical_root)
                if previous_root.exists() else None)
            refreshed = self._refresh_stale_planning_snapshot(
                planning_snapshot, canonical_root=canonical_root,
                rebuild_missing=True)
            if refreshed is not planning_snapshot or bound is None:
                superseded_root = previous_root
                planning_snapshot = refreshed
                bound = self._bound_snapshot(
                    planning_snapshot, canonical_root=canonical_root)
                if engine == "kimi" and bound[1] != previous_root:
                    thread_id = None
            repository, planning_root = bound
        else:
            repository = observe_repository(Path(payload["repository"]["root"]))
            planning_root = Path(repository["root"])
        impact_snapshot = planning_impact_snapshot(
            self.graph, repository, repo_root=str(planning_root))
        impact_dossier = impact_snapshot.pop("_selected_envelope", None)
        try:
            digest = repository_digest(
                planning_root, str(repository.get("base_commit") or ""),
                repository.get("slug"))
        except (OSError, ValueError, subprocess.SubprocessError):
            digest = {}
        owner_text = "\n".join(
            str(item.get("text") or "")
            for item in payload.get("turns") or []
            if item.get("role") != "oracle"
        )
        prior_mission = _prior_proposed_mission(payload)
        prior_covers = (prior_mission or {}).get("covers")
        coverage_instruction = (
            "Previous proposal mission.covers: " + json.dumps(prior_covers)
            + ". Preserve this exact list unless the reply changes scope.\n\n"
            if prior_covers else ""
        )
        gate_obligations = planning_gate_obligations(
            planning_root, proposal=[owner_text, user_message],
            prior_mission=prior_mission,
            impact_dossier=impact_dossier)
        effort = classify_oracle_effort(
            f"{owner_text}\n{user_message}".strip(), digest)
        interview = dict(payload.get("planning_interview") or {})
        answering_interview = bool(
            interview.get("question_batch") and
            interview.get("owner_answer") is None)
        round_no = int(interview.get("round") or 1)
        interview_instruction = (
            f"This is owner response {round_no} to the pre-proposal "
            "interview. The recorded question batch and answer are supplied "
            "verbatim below. You MUST now produce kind=\"proposal\" with the "
            "complete Mission; make reasonable assumptions for anything still "
            "unstated and ask no further question.\n\n"
            f"Recorded question batch:\n{interview.get('question_batch')}\n\n"
            f"Recorded owner answer:\n{user_message}\n\n"
            if answering_interview else ""
        )
        # Impact evidence is advisory instructional context, not part of the
        # owner's words: it renders in the preamble before the "Brian's
        # reply:" label so the reply text stays exactly what Brian wrote.
        fields = dict(
            repository=json.dumps(repository),
            competing=self._competing_work_context(repository),
            recovery_context=(
                (recovery_context + "\n\n" if recovery_context else "")
                + self._host_proof_context(conversation)),
            interview_instruction=(
                interview_instruction + coverage_instruction
                + f"{planning_impact_context(impact_snapshot, graph=self.graph)}\n\n"
                + f"{planning_gate_obligations_context(gate_obligations)}\n\n"),
            user_message=user_message,
        )
        if thread_id != payload.get("thread_id"):
            fields["recovery_context"] = (
                "Kimi continuation: requested resume; starting a fresh session "
                "because the planning directory changed.\n\n"
                + _transcript_block(payload) + "\n\n" + fields["recovery_context"])
        prompt = _REPLY_PROMPT.format(**fields)
        turn_kwargs = dict(
            transport=transport, template=REPLY_TEMPLATE,
            planning_root=planning_root, engine=engine,
            check_conversation=SimpleNamespace(id=conversation.id, payload={
                **payload, "repository": repository,
                "planning_snapshot": planning_snapshot,
                "planning_impact": impact_snapshot,
                "planning_impact_dossier": impact_dossier,
                "turns": [*payload["turns"],
                          {"role": actor, "text": user_message}],
            }),
            planning_job_id=planning_job_id, workdir=planning_root,
            stream_path=stream_path, reasoning_effort=effort["effort"])
        # The CLI session lives on the host that planned this conversation;
        # another host has none (every reply from the core failed with "No
        # conversation found with session ID", 2026-10-13). The loop then
        # replays the transcript in a fresh session.
        parsed, turn, hops, _observations = self._look_then_decide(
            prompt=prompt, thread_id=thread_id,
            earlier=lambda: _transcript_block(payload), **turn_kwargs)
        quota_observation = _turn_quota_signal(engine, turn.message)
        # The reply prompt embeds call-time state (fresh observation,
        # competing-work context) that no replay can rebuild — keep the text.
        oracle_turns = [(hop_parsed, hop_turn, hop_ref, hop_prompt)
                        for hop_parsed, hop_turn, hop_prompt, hop_ref in hops]
        turns = list(payload["turns"])
        turns.append({"role": actor, "text": user_message, "at": utc_now()})
        for oracle_parsed, oracle_turn, prompt_ref, prompt_text in oracle_turns:
            turns.append({"role": "oracle",
                          "text": oracle_parsed.get("text", ""),
                          "kind": oracle_parsed["kind"], "at": utc_now(),
                          "mission": _bounded_mission_body(
                              oracle_parsed.get("mission")),
                          "tokens": oracle_turn.tokens,
                          "usage": oracle_turn_usage(oracle_turn),
                          "reasoning_effort": effort["effort"],
                          "reasoning_effort_evidence": effort["evidence"],
                          "prompt_ref": prompt_ref,
                          **({"prompt": prompt_text} if prompt_text else {})})
        if answering_interview:
            interview["owner_answer"] = user_message
            if parsed["kind"] == "message":
                # The planner asked again despite the instruction. Record
                # the new batch as its own open round (the answered one
                # kept under ``earlier``) so it can still be answered: the
                # Brain within its grant's round budget, the owner without
                # limit. Failing the reply here used to park the Idea in
                # planning with nobody told (2026-09-05 review finding).
                interview = {
                    "question_batch": _interview_question_batch(
                        parsed.get("text", "")),
                    "owner_answer": None, "round": round_no + 1,
                    "earlier": list(interview.get("earlier") or []) + [{
                        "question_batch": interview.get("question_batch"),
                        "owner_answer": user_message}],
                }
        updated_payload = {
            **payload, "thread_id": turn.thread_id or thread_id,
            "repository": repository, "turns": turns,
            **({"follow_ups": parsed["follow_ups"]}
               if parsed.get("follow_ups") is not None else {}),
            **idea_requirements.conversation_fields(payload, parsed),
            "planning_impact": impact_snapshot,
            "planning_gate_obligations": gate_obligations,
            **({"planning_impact_dossier": impact_dossier}
               if impact_dossier else {}),
            **({"planning_interview": interview}
               if interview else {}),
            **({"planning_snapshot": planning_snapshot}
               if isinstance(planning_snapshot, dict) else {}),
        }
        if impact_dossier is None:
            updated_payload.pop("planning_impact_dossier", None)
        updated = self.graph.put_node(
            "Conversation",
            updated_payload,
            # `**payload` carries the requested mix forward: a reply never
            # renegotiates the phase selections Brian made when he started.
            {"creator": "oracle", "model": engine,
             **({"engine_mix": payload["engine_mix"]}
                if payload.get("engine_mix") else {}),
             **({"planning_job": planning_job_id} if planning_job_id else {})},
        )
        self.graph.put_edge(updated.id, conversation.id, "supersedes")
        if superseded_root is not None:
            self._remove_superseded_planning_snapshot(
                superseded_root, planning_root, canonical_root=canonical_root)
        if answering_interview and parsed["kind"] not in {"proposal", "message", "project_plan"}:
            raise OracleError("oracle.interview_proposal_required")
        return self._advance(updated, parsed, idea=None,
                             retained_contracts=retained_contracts,
                             planning_job_id=planning_job_id,
                             quota_observation=quota_observation,
                             correction=lambda correction_prompt: self._resume_turn(
                                 transport, prompt=correction_prompt,
                                 conversation_id=updated.id, planning_job_id=planning_job_id,
                                 thread_id=updated_payload["thread_id"],
                                 replay=lambda: _transcript_block(updated_payload),
                                 workdir=planning_root, stream_path=stream_path,
                                 reasoning_effort=effort["effort"]).message)

    def _host_proof_context(self, conversation: Node) -> str:
        """Use the nearest proposal's recorded failures, never repository artifacts."""
        from ..bundles import collect_mission_bundle
        from ..evidence import host_proof_failures, render_host_proof_failures
        seen = set()
        while conversation.id not in seen:
            seen.add(conversation.id)
            proposals = [node for _, node in self.graph.neighbors(
                conversation.id, edge_type="proposes", direction="out")
                if node.type == "Mission"]
            if proposals:
                if len(proposals) != 1:
                    return ""
                failures = host_proof_failures(collect_mission_bundle(self.graph, proposals[0].id))
                return render_host_proof_failures(failures)
            parents = [node for _, node in self.graph.neighbors(
                conversation.id, edge_type="supersedes", direction="out")
                if node.type == "Conversation"]
            if len(parents) != 1:
                return ""
            conversation = parents[0]
        return ""

    def _competing_work_context(self, repository: dict, *, limit: int = 12) -> str:
        """Bounded repository-local concurrency context, never authority.

        Oracle uses this to avoid colliding scopes; admission remains the
        service's mechanical decision.
        """
        root = str(repository.get("root") or "")
        peers = []
        try:
            bound = max(0, min(int(limit), 20))
            rows = self.graph.mission_rows(states=("APPROVED", "RUNNING", "VERIFYING", "REVIEWING"),
                                            repository_root=root, limit=bound, tolerate_missing=True) if bound else []
            for row in rows:
                node = self.graph.get(row["mission_id"])
                payload = dict(node.payload) if node else {}
                if str((payload.get("repository") or {}).get("root") or "") != root:
                    continue
                peers.append({"mission_id": row["mission_id"],
                    "goal": payload.get("goal"), "state": row["state"],
                    "writable_paths": list(payload.get("writable_paths") or []),
                    "blocker": row["blocked_reason"]})
                if len(peers) >= max(0, min(int(limit), 20)):
                    break
        except Exception:
            peers = []
        return ("Competing repository work (bounded, advisory; do not expand "
                "scope to resolve it): " + json.dumps(peers))

    def completed_job(self, planning_job_id: str | None) -> dict | None:
        """Rebuild a result if graph appends committed before job completion."""
        if not planning_job_id:
            return None
        conversations = [
            node for node in self.graph.planning_job_nodes("Conversation", planning_job_id)
            if node.payload.get("status") != "failed"
            and not any(
                other.type == "Conversation" for _, other
                in self.graph.neighbors(
                    node.id, edge_type="supersedes", direction="in"))
            and self._conversation_has_idea_source(node)
        ]
        if not conversations:
            return None
        conversation = conversations[-1]
        if conversation.payload.get("project_planned"):
            return self._project_planned_view(conversation)
        proposals = [node for _, node in self.graph.neighbors(
            conversation.id, edge_type="proposes", direction="out")
                     if node.type == "Mission"]
        last = dict(conversation.payload.get("turns", [])[-1])
        if not proposals:
            return {"state": "PLANNING", "conversation_id": conversation.id,
                    "message": last.get("text", "")}
        mission = proposals[-1]
        decisions = [node for _, node in self.graph.neighbors(
            mission.id, edge_type="decides", direction="in")
                     if node.type == "Decision"]
        decision = decisions[-1] if decisions else None
        payload = dict(mission.payload)
        if decision is None:
            # This is a resumed publication, not approval: retain the exact
            # Mission and add only its missing question under today's policy.
            return self._advance(conversation, {"kind": "proposal", "text": last.get("text", "")},
                idea=None, planning_job_id=planning_job_id, recovered_mission=mission)
        try:
            approval_binding.require_mission_decision(
                self.graph, mission.id, payload, decision.id, answerable=False)
        except approval_binding.ApprovalBindingError as exc:
            raise OracleError("oracle.approval_decision_invalid", {"reason": exc.code}) from exc
        return {"state": "SPEC_READY", "conversation_id": conversation.id,
                "mission_id": mission.id,
                "decision_id": decision.id,
                "message": last.get("text", ""), "mission": payload,
                "mission_digest": mission_digest(payload),
                **({"planning_readiness_repairs":
                    payload["planning_readiness_repairs"]}
                   if payload.get("planning_readiness_repairs") else {})}

    def _idea_family_ids(self, idea: Node) -> set[str]:
        idea_ids, frontier = set(), [idea]
        while frontier:
            current = frontier.pop()
            if current.id in idea_ids:
                continue
            idea_ids.add(current.id)
            for direction in ("in", "out"):
                frontier.extend(
                    node for _, node in self.graph.neighbors(
                        current.id, edge_type="supersedes",
                        direction=direction)
                    if node.type == "Idea")
        return idea_ids

    def _latest_planning_failure(self, idea: Node) -> dict | None:
        """Return the newest failed planning fact across one Idea family."""
        failures = []
        for idea_id in self._idea_family_ids(idea):
            for _, conversation in self.graph.neighbors(
                    idea_id, edge_type="derived_from", direction="in"):
                if conversation.type != "Conversation":
                    continue
                for head in conversation_heads(self.graph, conversation):
                    failure = head.payload.get("planning_failure")
                    if (head.payload.get("status") == "failed"
                            and isinstance(failure, dict)
                            and failure.get("code")
                            in _CORRECTABLE_PLANNING_FAILURES):
                        failures.append((head.id, dict(failure)))
        return max(failures, default=("", None), key=lambda row: row[0])[1]

    def _conversation_has_idea_source(self, conversation: Node) -> bool:
        """A reply inherits the root Conversation's durable Idea source."""
        return self._origin_idea(conversation) is not None

    def _origin_idea(self, conversation: Node) -> Node | None:
        """The root Idea a Conversation, or any reply ancestor, derives from."""
        frontier, seen = [conversation], set()
        while frontier:
            current = frontier.pop()
            if current.id in seen:
                continue
            seen.add(current.id)
            for _, source in self.graph.neighbors(
                    current.id, edge_type="derived_from", direction="out"):
                if source.type == "Idea":
                    return source
            frontier.extend(
                older for _, older in self.graph.neighbors(
                    current.id, edge_type="supersedes", direction="out")
                if older.type == "Conversation")
        return None

    def _successor_routing_context(
        self, conversation: Node, routing_ledger: dict,
    ) -> dict | None:
        """Bind the nearest prior proposal to existing failure accounting.

        A reply Conversation supersedes its older Conversation, whose
        proposal is the predecessor that ``MissionService`` links after the
        new spec is absorbed.  Walking that already-recorded lineage here
        makes routing see the same predecessor before the successor Mission
        exists.  Failure kind comes only from the routing ledger projection
        built with the scoreboard's classifier.
        """
        if not conversation.id:
            # A check preview's unsaved Conversation has no lineage, and the
            # native graph refuses an unknown anchor (2026-11-03: every first
            # plan that checked its draft failed with graph.node_missing).
            return None
        frontier = [conversation]
        seen_conversations: set[str] = set()
        predecessor = None
        while frontier and predecessor is None:
            current = frontier.pop(0)
            if current.id in seen_conversations:
                continue
            seen_conversations.add(current.id)
            proposals = sorted(
                (node for _, node in self.graph.neighbors(
                    current.id, edge_type="proposes", direction="out")
                 if node.type == "Mission"),
                key=lambda node: node.id, reverse=True,
            )
            if proposals:
                predecessor = proposals[0]
                break
            frontier.extend(
                node for _, node in self.graph.neighbors(
                    current.id, edge_type="supersedes", direction="out")
                if node.type == "Conversation"
            )
        if predecessor is None:
            return None

        failure_by_mission = {
            str(row.get("mission_id")): row.get("failure")
            for row in routing_ledger.get("failure_accounting") or []
        }
        chain = []
        pending = [predecessor]
        seen_missions: set[str] = set()
        escalation_in_chain = False
        while pending:
            current = pending.pop(0)
            if current.id in seen_missions:
                continue
            seen_missions.add(current.id)
            chain.append(current.id)
            decision = current.payload.get("routing_decision") or {}
            rationale = current.payload.get("routing_rationale") or {}
            escalation_in_chain = escalation_in_chain or (
                decision.get("winning_rule") == "escalation"
                or (rationale.get("evidence") or {}).get("winning_rule")
                == "escalation"
            )
            pending.extend(
                node for _, node in self.graph.neighbors(
                    current.id, edge_type="supersedes", direction="out")
                if node.type == "Mission"
            )
        return {
            "mission_id": predecessor.id,
            "failure": failure_by_mission.get(predecessor.id),
            "escalation_in_chain": escalation_in_chain,
            "failure_chain_mission_ids": chain,
        }

    # -- internals ---------------------------------------------------------
    @staticmethod
    def _bound_snapshot(
        binding: dict, *, canonical_root: str,
    ) -> tuple[dict, Path]:
        snapshot = Path(str(binding.get("snapshot_root") or "")).resolve()
        observed = observe_repository(snapshot)
        status = subprocess.run(
            ["/usr/bin/git", "status", "--porcelain", "--untracked-files=all",
             "--ignored=matching"],
            cwd=snapshot, env=_GIT_ENV, capture_output=True, text=True,
            check=False,
        )
        if (status.returncode or status.stdout
                or observed["base_commit"] != binding.get("commit")
                or binding.get("canonical_root") !=
                str(Path(canonical_root).expanduser().resolve())
                or observed.get("slug") != binding.get("slug")):
            raise OracleError("repository.planning_snapshot_invalid")
        repository = {
            **observed,
            "root": str(Path(canonical_root).expanduser().resolve()),
            "base_branch": binding.get("branch"),
            "base_commit": binding.get("commit"),
            "slug": binding.get("slug"),
        }
        return repository, snapshot

    @staticmethod
    def _refresh_stale_planning_snapshot(
        planning_snapshot: dict, *, canonical_root: str,
        rebuild_missing: bool = False,
    ) -> dict:
        """Pin a reply to a fresh worktree when origin/main moved.

        With ``rebuild_missing``, a bound folder that no longer exists is
        rebuilt at current origin/main even when the commit is unchanged;
        its stale worktree registration is pruned first.
        """
        missing = rebuild_missing and not Path(
            str(planning_snapshot.get("snapshot_root") or "")).exists()
        if missing:
            subprocess.run(
                ["/usr/bin/git", "worktree", "prune"],
                cwd=canonical_root, env=_GIT_ENV, capture_output=True,
                text=True, check=False,
            )
        current = Planner._observe_origin_main(canonical_root)
        if not current or (
                current == planning_snapshot.get("commit") and not missing):
            return planning_snapshot
        fresh_root = (
            Path(str(planning_snapshot["snapshot_root"])).resolve().parent
            / f"refresh-{current}"
        )
        if not fresh_root.exists():
            added = subprocess.run(
                ["/usr/bin/git", "worktree", "add", "--quiet", "--detach",
                 str(fresh_root), current],
                cwd=canonical_root, env=_GIT_ENV, capture_output=True,
                text=True, check=False,
            )
            if added.returncode != 0 and not fresh_root.exists():
                raise OracleError(
                    "repository.planning_snapshot_refresh_failed",
                    (added.stderr or added.stdout).strip()[:300],
                )
        return {**planning_snapshot, "commit": current,
                "snapshot_root": str(fresh_root)}

    @staticmethod
    def _remove_superseded_planning_snapshot(
        previous_root: Path, current_root: Path, *, canonical_root: str,
    ) -> None:
        """Drop a reply's superseded snapshot worktree; never raise.

        Every refreshing reply left its earlier worktree on disk under
        planning-snapshots/<job-id>/. Only folders the registry owns are
        removed, and a failure only costs disk until the watchdog sweep.
        """
        try:
            owned = (state_root().expanduser().resolve()
                     / "planning-snapshots")
            previous = previous_root.resolve()
            if (previous == current_root.resolve()
                    or owned not in previous.parents
                    or not previous.exists()):
                return
            removed = subprocess.run(
                ["/usr/bin/git", "worktree", "remove", "--force",
                 str(previous)],
                cwd=canonical_root, env=_GIT_ENV, capture_output=True,
                text=True, check=False,
            )
            if removed.returncode != 0:
                raise OSError((removed.stderr or removed.stdout).strip()[:300])
        except Exception:  # cleanup must never fail the recorded reply
            _LOG.warning("superseded planning snapshot %s was not removed",
                         previous_root, exc_info=True)

    @staticmethod
    def _observe_origin_main(canonical_root: str) -> str:
        """Best-effort remote refresh followed by the local ref observation.

        The fetch can run the gh credential helper, which writes its state
        under HOME. With PATH alone, gh wrote .local/state/gh/device-id into
        the canonical checkout, and every later plan was refused as a dirty
        checkout (2026-10-28). Without a private home, skip the fetch.
        """
        from ..runner.github_git import GitHubEnvironmentError, github_credential_environment
        try:
            environment = github_credential_environment(_GIT_ENV)
        except GitHubEnvironmentError:
            environment = None
        if environment is not None:
            subprocess.run(
                ["/usr/bin/git", "fetch", "--quiet", "origin", "main"],
                cwd=canonical_root, env=environment, capture_output=True, text=True,
                check=False,
            )
        return Planner._origin_main_commit(canonical_root)

    @staticmethod
    def _origin_main_commit(canonical_root: str) -> str:
        """The local origin/main ref, as readiness's base_freshness reads it."""
        observed = subprocess.run(
            ["/usr/bin/git", "rev-parse", "--verify", "origin/main^{commit}"],
            cwd=canonical_root, env=_GIT_ENV, capture_output=True, text=True,
            check=False,
        )
        return observed.stdout.strip() if observed.returncode == 0 else ""

    def _bind_observed_base(
        self, conversation: Node, repository: dict,
        planning_job_id: str | None,
    ) -> tuple[dict, str, dict | None]:
        """The proposal's repository bound to the observed origin/main.

        Returns the repository, the tree readiness reads, and the repair
        record when the base moved. The rebinding takes the base_freshness
        recovery's observation path before validation and the digest, so a
        plan names the origin/main this host observes instead of waiting
        for readiness to refuse a stale base. A planning job claims it from
        that recovery's bounded budget. When origin/main is unobservable,
        the budget is spent or the tree cannot be bound, the conversation's
        observation stands and readiness still checks freshness.
        """
        canonical_root = str(repository.get("root") or "")
        snapshot = conversation.payload.get("planning_snapshot")
        observed_root = (str(snapshot.get("snapshot_root") or canonical_root)
                         if isinstance(snapshot, dict) else canonical_root)
        previous = str(repository.get("base_commit") or "")
        current = self._origin_main_commit(canonical_root) if canonical_root else ""
        if not current or current == previous:
            return repository, observed_root, None
        # Each correction canonicalizes again; one observation serves them all.
        bound = self.__dict__.setdefault("_observed_bases", {})
        key = (canonical_root, observed_root, current)
        if key in bound and Path(bound[key][1]).exists():
            return bound[key]
        record = {"check": "base_freshness", "from_base_commit": previous,
                  "observed_origin_main": current}
        if planning_job_id and not self._claim_planning_retry(
                planning_job_id, "base_freshness", {"observed_base": record},
                limit=_BASE_FRESHNESS_RECOVERY_ATTEMPTS):
            return repository, observed_root, None
        try:
            rebased, root = self._reobserve_readiness_base(
                conversation, {"repository": repository},
                planning_job_id or "proposal")
        except OracleError:
            return repository, observed_root, None
        rebound = rebased["repository"]
        if str(rebound.get("base_commit") or "") == previous:
            return repository, observed_root, None
        record["bound_base_commit"] = rebound.get("base_commit")
        bound[key] = (rebound, str(root), record)
        return bound[key]

    def _claim_planning_retry(
        self, planning_job_id: str | None, retry_class: str, trigger: dict,
        *, limit: int = 1,
    ) -> bool:
        """Atomically record a bounded recovery class for one job."""
        if not planning_job_id:
            return False
        return self.graph.claim_planning_retry(planning_job_id, retry_class, trigger, limit=limit)

    def _reobserve_readiness_base(
        self, conversation: Node, mission_payload: dict,
        planning_job_id: str,
    ) -> tuple[dict, str]:
        """Observe origin/main and bind readiness to its exact tree."""
        canonical_root = str(
            (mission_payload.get("repository") or {}).get("root") or "")
        snapshot = conversation.payload.get("planning_snapshot")
        if isinstance(snapshot, dict):
            refreshed = self._refresh_stale_planning_snapshot(
                snapshot, canonical_root=canonical_root,
                rebuild_missing=True)
            repository, observation_root = self._bound_snapshot(
                refreshed, canonical_root=canonical_root)
            return (_rebased_payload(mission_payload, repository),
                    str(observation_root))

        current = self._observe_origin_main(canonical_root)
        previous = str(
            (mission_payload.get("repository") or {}).get("base_commit") or "")
        if not current or current == previous:
            return mission_payload, canonical_root
        safe_job = re.sub(r"[^A-Za-z0-9_.-]", "-", planning_job_id)[:80]
        fresh_root = (
            Path(tempfile.gettempdir())
            / f"agentos-readiness-{safe_job}-{current}-{time.time_ns()}"
        )
        added = subprocess.run(
            ["/usr/bin/git", "worktree", "add", "--quiet", "--detach",
             str(fresh_root), current],
            cwd=canonical_root, env=_GIT_ENV, capture_output=True,
            text=True, check=False,
        )
        if added.returncode != 0:
            raise OracleError(
                "repository.planning_snapshot_refresh_failed",
                (added.stderr or added.stdout).strip()[:300],
            )
        observed = observe_repository(fresh_root)
        repository = {
            **observed,
            "root": canonical_root,
            "base_branch": (mission_payload.get("repository") or {}).get(
                "base_branch"),
            "slug": (mission_payload.get("repository") or {}).get("slug"),
        }
        return (_rebased_payload(mission_payload, repository), str(fresh_root))

    def _retry_fresh_readiness(
        self, conversation: Node, mission_payload: dict, blocking: list[dict],
        planning_job_id: str | None,
    ) -> tuple[dict, str] | None:
        """Refresh only the proposal's repository observation, up to three times."""
        if (len(blocking) != 1
                or blocking[0].get("id") != "base_freshness"
                or not planning_job_id):
            return None
        trigger = {"readiness_block": blocking[0]}
        if not self._claim_planning_retry(
                planning_job_id, "base_freshness", trigger,
                limit=_BASE_FRESHNESS_RECOVERY_ATTEMPTS):
            return None
        return self._reobserve_readiness_base(
            conversation, mission_payload, planning_job_id)

    @staticmethod
    def _serve_skew_trigger(
        mission_payload: dict, problems: list[str],
    ) -> dict | None:
        routing = [problem for problem in problems
                   if str(problem).startswith("invalid:routing.")]
        served = os.environ.get("AGENTOS_BUILD_COMMIT", "").strip().lower()
        checkout = str(
            (mission_payload.get("repository") or {}).get("base_commit") or ""
        ).strip().lower()
        if (not routing or not _COMMIT_RE.fullmatch(served)
                or not _COMMIT_RE.fullmatch(checkout) or served == checkout):
            return None
        return {"validation_problems": routing, "served_build": served,
                "checkout_tip": checkout}

    def _wait_for_deployment_convergence(self, checkout_tip: str) -> None:
        """Wait briefly for the deploy attestation to reach the observed tip.

        An absent attestation provides nothing useful to poll. When one is
        present, the deadline is authoritative: deployment trouble must not
        turn proposal validation into an unbounded wait.
        """
        root = self.graph.state_root
        attestation = root / "continuous-deploy.json"
        if not attestation.exists():
            return
        deadline = time.monotonic() + _SERVE_BUILD_CONVERGENCE_SECONDS
        while True:
            try:
                observed = json.loads(attestation.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                observed = {}
            if observed.get("deployed_commit") == checkout_tip:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(_SERVE_BUILD_CONVERGENCE_POLL_SECONDS, remaining))

    def _validate_proposal_once_more_for_serve_skew(
        self, mission_payload: dict, planning_job_id: str | None,
    ) -> list[str]:
        """Validate normally, with one provenance-bound serve-skew replay."""
        problems = validate_mission_payload(mission_payload)
        skew = self._serve_skew_trigger(mission_payload, problems)
        if (skew is not None and self._claim_planning_retry(
                planning_job_id, "serve_build_skew", skew)):
            self._wait_for_deployment_convergence(skew["checkout_tip"])
            return validate_mission_payload(mission_payload)
        return problems

    def _validated_mission(self, conversation: Node, parsed: dict,
                           planning_job_id: str | None) -> dict:
        mission_payload = self._canonical_mission(
            conversation, parsed, planning_job_id=planning_job_id)
        problems = self._validate_proposal_once_more_for_serve_skew(
            mission_payload, planning_job_id)
        problems = list(problems or ()) + idea_requirements.structural_problems(
            conversation.payload, parsed, mission_payload)
        if problems:
            raise OracleError("oracle.proposal_incomplete", problems)
        return mission_payload

    def _readiness_verdict(self, mission_payload: dict, parsed: dict) -> dict:
        return spec_gate.evaluate(
            mission_payload, mission_id="", graph=self.graph,
            observation_root=parsed.get("readiness_observation_root"))

    def amendment_readiness(self, mission_payload: dict, parsed: dict,
                            planning_job_id: str | None) -> dict | None:
        """Validate a prepared amendment and judge its readiness.

        The amendment service calls this before it takes the workspace
        write lock: the readiness gate runs git subprocesses, and one
        amendment held the lock for 312 s on 2026-10-08. The verdict is
        then handed to ``_advance`` unchanged. ``None`` means the
        repository is not readiness-gated.
        """
        problems = self._validate_proposal_once_more_for_serve_skew(
            mission_payload, planning_job_id)
        if problems:
            raise OracleError("oracle.proposal_incomplete", problems)
        if not _readiness_gated(mission_payload):
            return None
        return self._readiness_verdict(mission_payload, parsed)

    def _correct_readiness(
        self, conversation: Node, readiness: dict, blocking: list[dict],
        correction: Callable[[str], str], planning_job_id: str | None,
        original_mission: dict, retained_contracts: tuple | None = None,
    ) -> tuple[dict, dict, dict]:
        instruction = readiness.get("corrective_reply") or ""
        prompt = _READINESS_CORRECTION_PROMPT.format(
            blocking_findings=json.dumps([
                check for check in readiness.get("checks") or []
                if check.get("severity") == "blocking"], sort_keys=True),
            corrective_reply=instruction)
        engine = str(conversation.payload["engine"])
        accepted, restored = False, []
        dropped_additions, kept_additions = [], []
        proof_changes = []
        try:
            parsed = self._parse(correction(prompt))
            if parsed["kind"] != "proposal" or not parsed.get("mission"):
                raise OracleError("oracle.empty_proposal")
            restored = spec_gate.restore_execution_requests(original_mission, parsed["mission"])
            mission_payload = self._validated_mission(
                conversation, parsed, planning_job_id)
            from ..planning_consistency import (
                added_clauses, correction_findings, correction_proof_changes, preserve_correction_authority)
            # The accepted authority comes back by construction; the model's
            # repair is judged on what is left.
            mission_payload, authority_restored = preserve_correction_authority(
                original_mission, mission_payload, readiness,
                retained_contracts=retained_contracts)
            restored.extend(authority_restored)
            if restored:
                # The obligation contract was compiled for the model's
                # rewording; recompile it for the restored text, or approval
                # refuses the spec (obligation_contract.structured_reference,
                # the trust-page replan of 2026-10-27).
                from ..mission import compile_mission_obligations
                mission_payload.pop("obligation_contract", None)
                compile_mission_obligations(mission_payload)
            proof_changes = correction_proof_changes(original_mission, mission_payload, readiness,
                                                     retained_contracts=retained_contracts)
            preservation = correction_findings(original_mission, mission_payload, readiness,
                                                retained_contracts=retained_contracts)
            additions = added_clauses(preservation)
            if preservation and not additions:
                raise OracleError("oracle.spec_readiness_blocked", {"correction_findings": preservation})
            if additions:
                mission_payload, verdict, kept = self._settle_added_clauses(
                    original_mission, mission_payload, parsed, readiness,
                    retained_contracts, additions)
                if kept:
                    kept_additions = additions
                else:
                    dropped_additions = additions
            else:
                verdict = self._readiness_verdict(mission_payload, parsed)
            accepted = verdict.get("ready") is True
            return parsed, mission_payload, verdict
        finally:
            self.graph.put_node("Event", {
                "kind": "oracle.readiness_correction", "engine": engine,
                "conversation_id": conversation.id,
                "blocking_check_ids": [check["id"] for check in blocking],
                "corrective_reply": instruction,
                "prompt_ref": assembled_ref(READINESS_CORRECTION_TEMPLATE, prompt),
                "accepted": accepted,
                "restored": restored,
                "blocking": _bounded_readiness_checks(blocking),
                "outcome": "accepted" if accepted else "still_blocked",
                **({"dropped_additions": dropped_additions, "kept_additions": kept_additions}
                   if dropped_additions or kept_additions else {}),
                **({"proof_changes": proof_changes} if proof_changes else {}),
                **({"planning_job_id": planning_job_id} if planning_job_id else {}),
            }, {"creator": "oracle", "model": engine})

    def _settle_added_clauses(
        self, original_mission: dict, mission_payload: dict, parsed: dict,
        readiness: dict, retained_contracts: tuple | None, additions: list[dict],
    ) -> tuple[dict, dict, bool]:
        """Publish the correction without its added clauses unless readiness needs them.

        The additions are dropped or kept together, never chosen one by one;
        each version gets its own obligation contract and preservation check.
        """
        from ..mission import compile_mission_obligations
        from ..planning_consistency import (
            added_clauses, correction_findings, drop_added_clauses)
        for kept in (False, True):
            candidate = mission_payload if kept else drop_added_clauses(mission_payload, additions)
            candidate.pop("obligation_contract", None)
            compile_mission_obligations(candidate)
            preservation = correction_findings(original_mission, candidate, readiness,
                                                retained_contracts=retained_contracts)
            if preservation and not (kept and added_clauses(preservation)):
                raise OracleError("oracle.spec_readiness_blocked", {"correction_findings": preservation})
            verdict = self._readiness_verdict(candidate, parsed)
            if verdict.get("ready") is True:
                break
        return candidate, verdict, kept

    @staticmethod
    def _mechanical_repair(parsed: dict, readiness: dict, applied: dict[str, dict]) -> dict | None:
        """The proposal after the first mechanical repair not yet applied, or None.

        Each repair runs at most once; its record lands in ``applied``.
        """
        from ..planning_consistency import MECHANICAL_REPAIRS
        for name, repair in MECHANICAL_REPAIRS:
            result = None if name in applied else repair(parsed.get("mission") or {}, readiness)
            if result is not None:
                applied[name] = result[1]
                return {**parsed, "mission": result[0]}
        return None

    @staticmethod
    def _with_readiness_repairs(mission_payload: dict, applied: dict[str, dict]) -> dict:
        """Append each mechanical repair record to planning_readiness_repairs."""
        if applied:
            records = list(mission_payload.get("planning_readiness_repairs") or [])
            mission_payload["planning_readiness_repairs"] = records + [
                record for record in applied.values() if record not in records]
        return mission_payload

    def _answer_field_questions(
        self, conversation: Node, parsed: dict, questions: list[dict],
        correction: Callable[[str], str], planning_job_id: str | None,
    ) -> dict:
        """Ask one single-entry question per spec_lint-blocked clause and splice each answer.

        The reply's text replaces only the asked entry; a full proposal reply
        contributes only that entry. A reply with no usable replacement is
        refused as today, without a whole-proposal turn.
        """
        from ..planning_consistency import field_answer, splice_field_answer
        engine = str(conversation.payload["engine"])
        proposal = parsed.get("mission") or {}
        for question in questions:
            prompt = _FIELD_CORRECTION_PROMPT.format(
                field=question["field"], index=question["index"], text=question["text"],
                findings=json.dumps(question["findings"], sort_keys=True))
            reply_kind, accepted = None, False
            try:
                reply = self._parse(correction(prompt))
                reply_kind = reply["kind"]
                replacement = field_answer(reply, question)
                try:
                    if replacement is None:
                        raise ValueError("planning.field_answer_missing")
                    proposal = splice_field_answer(proposal, question, replacement)
                except ValueError as error:
                    raise OracleError("oracle.spec_readiness_blocked", {
                        "field_question": question, "refusal": str(error)}) from error
                accepted = True
            finally:
                self.graph.put_node("Event", {
                    "kind": "oracle.field_correction", "engine": engine,
                    "conversation_id": conversation.id,
                    "field": question["field"], "index": question["index"],
                    "findings": question["findings"],
                    "prompt_ref": assembled_ref(FIELD_CORRECTION_TEMPLATE, prompt),
                    "reply_kind": reply_kind, "accepted": accepted,
                    **({"planning_job_id": planning_job_id} if planning_job_id else {}),
                }, {"creator": "oracle", "model": engine})
        return {**parsed, "mission": proposal}

    def _record_approval_decision(self, mission: Node, payload: dict, planning_job_id: str | None):
        """Called inside publication's transaction; reuse without duplication."""
        cards = [node for _, node in self.graph.neighbors(mission.id, edge_type="decides", direction="in")
                 if node.type == "Decision" and ("mission_digest" in node.payload
                     or "approve" in (node.payload.get("options") or []))]
        current = [card for card in cards if self.graph.head_of(card.id).id == card.id]
        if cards:
            if len(current) != 1:
                raise OracleError("oracle.approval_decision_ambiguous", mission.id)
            return approval_binding.require_mission_decision(
                self.graph, mission.id, mission.payload, current[0].id, answerable=False)
        rows = self.graph.mission_rows(mission_id=mission.id, tolerate_missing=True)
        if rows and rows[0]["state"] != "SPEC_READY":
            raise OracleError("oracle.approval_decision_active", mission.id)
        approval_binding.revalidate(payload.get(approval_binding.BINDING_FIELD),
                                    digest=mission_digest(dict(mission.payload)))
        decision = self.graph.put_node("Decision", payload,
            {"creator": "agentos", **({"planning_job": planning_job_id} if planning_job_id else {})})
        self.graph.put_edge(decision.id, mission.id, "decides")
        return decision

    def _advance(self, conversation: Node, parsed: dict, *, idea: Node | None,
                 planning_job_id: str | None = None,
                 quota_observation: dict | None = None,
                 correction: Callable[[str], str] | None = None,
                 prepared_mission: dict | None = None,
                 readiness: dict | None = None,
                 preflight_findings: list[dict] | None = None,
                 recovered_mission: Node | None = None,
                 retained_contracts: tuple | None = None) -> dict:
        if parsed["kind"] == "project_plan":
            return self._plan_project(conversation, parsed, idea=idea, correction=correction,
                                      planning_job_id=planning_job_id)
        if parsed["kind"] == "already_satisfied":
            unnamed = [identity for identity in idea_requirements.remaining(conversation.payload)
                       if not re.search(rf"\b{identity}\b", str(parsed.get("text") or ""))]
            if unnamed:
                raise OracleError("oracle.proposal_incomplete", [
                    "already_satisfied must name each open requirement with the code or "
                    f"test that satisfies it; not named: {', '.join(unnamed)}"])
            origin = idea or self._origin_idea(conversation)
            return {
                "state": "ALREADY_SATISFIED",
                "conversation_id": conversation.id,
                "idea_id": origin.id if origin else None,
                "message": parsed.get("text", ""),
                "execution_role": conversation.payload.get("execution_role"),
                **({"quota_observation": quota_observation}
                   if quota_observation else {}),
            }
        if parsed["kind"] != "proposal":
            return {
                "state": "PLANNING",
                "conversation_id": conversation.id,
                "message": parsed.get("text", ""),
                "execution_role": conversation.payload.get("execution_role"),
                **({"quota_observation": quota_observation}
                   if quota_observation else {}),
            }
        if recovered_mission is not None:
            mission_payload = dict(recovered_mission.payload)
        elif prepared_mission is None and not parsed.get("mission"):
            raise OracleError("oracle.empty_proposal")
        elif prepared_mission is None:
            mission_payload = self._validated_mission(conversation, parsed, planning_job_id)
        else:
            # Only the structured amendment service passes a prepared payload.
            # It still crosses every validation, readiness and approval gate:
            # the service runs amendment_readiness before its write lock and
            # passes the verdict as ``readiness``.
            mission_payload = prepared_mission
        if recovered_mission is None and _readiness_gated(mission_payload):
            if readiness is None:
                readiness = self._readiness_verdict(mission_payload, parsed)
            first_blocking = None
            correction_used = deterministic_used = False
            mechanical_repairs: dict[str, dict] = {}
            while readiness.get("ready") is not True:
                blocking = [
                    {key: check.get(key) for key in
                     ("id", "status", "severity", "remedy")}
                    for check in readiness.get("checks") or []
                    if check.get("severity") == "blocking"
                ]
                if first_blocking is None:
                    first_blocking = blocking
                if prepared_mission is not None:
                    raise OracleError("oracle.spec_readiness_blocked", {
                        "first_blocking_checks": blocking,
                        "post_correction_blocking_checks": blocking})
                refreshed = self._retry_fresh_readiness(
                    conversation, mission_payload, blocking, planning_job_id)
                if refreshed is None:
                    from ..planning_consistency import deterministic_repair
                    repaired = None if deterministic_used else deterministic_repair(parsed.get("mission") or {}, readiness)
                    if repaired is not None:
                        # A closed repair class needs no model turn (PR #1248, change 3); the
                        # repaired proposal re-derives every field like a model correction.
                        deterministic_used, parsed = True, {**parsed, "mission": repaired}
                        mission_payload = self._with_readiness_repairs(
                            self._validated_mission(conversation, parsed, planning_job_id), mechanical_repairs)
                        readiness = self._readiness_verdict(mission_payload, parsed)
                        continue
                    mechanical = None if correction_used else self._mechanical_repair(
                        parsed, readiness, mechanical_repairs)
                    if mechanical is not None:
                        parsed = mechanical
                        mission_payload = self._with_readiness_repairs(
                            self._validated_mission(conversation, parsed, planning_job_id), mechanical_repairs)
                        readiness = self._readiness_verdict(mission_payload, parsed)
                        continue
                    from ..planning_consistency import field_questions
                    questions = field_questions(parsed.get("mission") or {}, readiness)
                    if correction is not None and not correction_used and questions:
                        # One clause per question: the model cannot rewrite what
                        # it was not asked, so nothing ends correction_not_preserved.
                        correction_used = True
                        parsed = self._answer_field_questions(
                            conversation, parsed, questions, correction, planning_job_id)
                        mission_payload = self._with_readiness_repairs(
                            self._validated_mission(conversation, parsed, planning_job_id), mechanical_repairs)
                        readiness = self._readiness_verdict(mission_payload, parsed)
                        continue
                    if correction is not None and not correction_used:
                        correction_used = True
                        parsed, mission_payload, readiness = self._correct_readiness(
                            conversation, readiness, blocking, correction,
                            planning_job_id, mission_payload,
                            retained_contracts if parsed.get("proposal_source") == "model" else None)
                        mission_payload = self._with_readiness_repairs(mission_payload, mechanical_repairs)
                        continue
                    raise OracleError(
                        "oracle.spec_readiness_blocked", {
                            "first_blocking_checks": first_blocking,
                            "post_correction_blocking_checks": blocking,
                        })
                mission_payload, observation_root = refreshed
                readiness = spec_gate.evaluate(
                    mission_payload, mission_id="", graph=self.graph,
                    observation_root=observation_root)
        # The product-planning gate only judges proposals that engage it: a
        # `product_gate` block is additive and optional, so missions that
        # never carry one keep proceeding exactly as before this gate
        # existed. One that does engage it is evaluated fail-closed by the
        # shared classifier — the same rule agentos/brain.py applies.
        if "product_gate" in mission_payload:
            gate_result = product_gate.evaluate(mission_payload, graph=self.graph)
            if gate_result.blocked:
                raise OracleError(
                    "oracle.product_gate_blocked", gate_result.problems)
        # Graph memory: similar past missions and how they ended, snapshotted
        # into the immutable Decision. A memory failure never kills a proposal.
        fast_path = recovered_mission is not None or policy_mod.fast_path_enabled()
        try:
            if fast_path:
                art, art_summary = [], ""
            else:
                from ..memory import prior_art, summarize
                art = prior_art(
                    self.graph,
                    text=f"{mission_payload.get('goal', '')} "
                         f"{mission_payload.get('outcome', '')}",
                    repo_root=(mission_payload.get("repository") or {}).get("root"),
                )
                art_summary = summarize(art)
        except Exception:
            art, art_summary = [], ""
        # What the approval card claims is "this graph is intact", so the
        # claim is sourced from the whole-graph aggregate — payload chain,
        # envelope chain, and asserted-edge chain — never the payload chain
        # alone. It reads the last completed aggregate and carries its
        # verified_at, so publishing never runs a synchronous full rehash.
        integrity_claim = card_integrity_claim(self.graph)
        impact_findings = list(
            (mission_payload.get("planning_impact") or {}).get(
                "impact_preflight_findings") or [])
        if fast_path:
            decision_preflight = impact_findings
            if recovered_mission is not None:
                decision_preflight = [*impact_findings, {
                    "code": "planning.recovered_preflight_pending", "severity": "warning",
                    "message": "Recovered approval question; current preflight runs at explicit approval."}]
        else:
            # The amendment service prepares these findings before its write
            # lock and binds them to the repository inputs they read.
            decision_preflight = (
                [dict(finding) for finding in preflight_findings]
                if preflight_findings is not None else
                preflight_verification(
                    [list(argv) for argv in
                     mission_payload.get("verification_commands") or []],
                    writable_paths=list(
                        mission_payload.get("writable_paths") or []),
                    repo_root=str(
                        (mission_payload.get("repository") or {}).get("root")
                        or "") or None,
                    payload=mission_payload,
                ))
            if "impact_dossier" not in mission_payload:
                decision_preflight = impact_findings + decision_preflight
        if recovered_mission is None:
            decision_preflight = _structure_growth_decision_preflight(
                mission_payload, decision_preflight)
            # Each change the host made to the plan is one informational line.
            decision_preflight = [*decision_preflight, *spec_gate.repair_notices(
                mission_payload.get("planning_readiness_repairs"))]
        decision_payload = {
                "title": f"Approve mission: {mission_payload['goal'][:80]}",
                "why_now": parsed.get("text", ""),
                "options": ["approve", "revise", "discard"],
                "default": "none — mission waits for you",
                "consequence_if_ignored": "nothing runs",
                "mission_digest": mission_digest(mission_payload),
                "base_commit": mission_payload["repository"]["base_commit"],
                # Approval binds this exact Mission for a bounded window
                # under the policy in force now.
                approval_binding.BINDING_FIELD: approval_binding.issue(
                    mission_digest(mission_payload)),
                # Travel with the approval prompt so a bad verification
                # command is visible before the approve button, not after.
                "verification_preflight": decision_preflight,
                # Evidence pack: everything a 15-second decision needs,
                # rendered identically in push, mobile card, and desktop.
                "evidence_pack": {
                    **({"follow_up_count": len(conversation.payload["follow_ups"])}
                       if conversation.payload.get("follow_ups") is not None else {}),
                    **_evidence_pack(
                        mission_payload,
                        graph=self.graph,
                        integrity_claim=integrity_claim,
                    ),
                    "prior_art": art,
                    "prior_art_summary": art_summary,
                    # Additive advisory field: shape bands plus measured
                    # history. Existing fields and options stay untouched.
                    "spec_shape": _spec_shape_pack(
                        self.graph, mission_payload, fast_path=fast_path),
                },
            }
        # Readiness, prior art and card evidence above can run processes.
        # Only the head/fence check and four appends hold the write lock.
        with self.graph.transaction():
            if self.graph.head_of(conversation.id).id != conversation.id:
                raise OracleError("oracle.proposal_conversation_moved")
            if recovered_mission is None:
                mission = self.graph.put_node(
                    "Mission", mission_payload,
                    {"creator": "oracle", "model": str(conversation.payload["engine"]),
                     "conversation": conversation.id,
                     **({"planning_job": planning_job_id} if planning_job_id else {})})
                self.graph.put_edge(conversation.id, mission.id, "proposes")
            else:
                mission = self.graph.require(recovered_mission.id)
                if mission.digest != recovered_mission.digest:
                    raise OracleError("oracle.approval_decision_mission_changed", mission.id)
                proposals = [node for _, node in self.graph.neighbors(
                    conversation.id, edge_type="proposes", direction="out") if node.type == "Mission"]
                if not proposals or proposals[-1].id != mission.id:
                    raise OracleError("oracle.proposal_mission_moved", mission.id)
            decision = self._record_approval_decision(mission, decision_payload, planning_job_id)
        return {
            "state": "SPEC_READY",
            "conversation_id": conversation.id,
            "mission_id": mission.id,
            "decision_id": decision.id,
            "message": parsed.get("text", ""),
            "mission": mission_payload,
            "mission_digest": mission_digest(mission_payload),
            "execution_role": mission_payload.get("execution_role"),
            **({"quota_observation": quota_observation}
               if quota_observation else {}),
            **({"criteria_coverage_repair": parsed["criteria_coverage_repair"]}
               if parsed.get("criteria_coverage_repair") else {}),
            **({"planning_readiness_repairs":
                mission_payload["planning_readiness_repairs"]}
               if mission_payload.get("planning_readiness_repairs") else {}),
        }

    def _plan_project(self, conversation: Node, parsed: dict, *, idea: Node | None,
                      correction: Callable[[str], str] | None,
                      planning_job_id: str | None = None) -> dict:
        """Check a whole-project plan and queue its groups; one correction turn per finding set."""
        from .. import project_plan
        from ..errors import ServiceError
        from ..idea_queue import IdeaQueue
        from ..transitions import FINAL_STATES
        origin = idea or self._origin_idea(conversation)
        if (origin is None or not conversation.payload.get("work_binding")
                or conversation.payload.get("requirements_fixed")):
            raise OracleError("oracle.proposal_incomplete", [
                "a project plan needs a queued idea whose requirements are not fixed; "
                "propose one mission instead"])
        queue = IdeaQueue(self.graph, mission_row=lambda identity: None)
        root, head, ids = queue.lifecycle(origin.id)
        if project_plan.PROJECT_TAG not in (root.payload.get("tags") or []):
            raise OracleError("oracle.proposal_incomplete", [
                "only an idea queued as a project brief is planned as a project; "
                "propose the next mission and cover its requirements instead"])
        if head.payload.get("status") not in ("planning", "queued"):
            raise OracleError("oracle.proposal_incomplete", [
                f"this idea is already {head.payload.get('status')}; it cannot be planned "
                "as a project again"])
        live = [mission.id for mission in self._family_missions(ids)
                if self._mission_state(mission.id) not in FINAL_STATES]
        if live:
            raise OracleError("oracle.proposal_incomplete", [
                "a Build from this idea is still open (" + ", ".join(live) + "); "
                "it must finish or be cancelled before the idea becomes a project"])
        for attempt in range(PROJECT_PLAN_CORRECTIONS + 1):
            try:
                requirements, groups = project_plan.check(parsed.get("requirements"), parsed.get("groups"))
                break
            except ServiceError as exc:
                findings = [str(item) for item in exc.detail or ()]
                if correction is None or attempt == PROJECT_PLAN_CORRECTIONS:
                    raise OracleError("oracle.proposal_incomplete", ["project plan: " + "; ".join(findings)])
                parsed = self._parse(correction(_PROJECT_PLAN_CORRECTION_PROMPT.format(
                    findings="\n".join(f"- {item}" for item in findings))))
                if parsed["kind"] != "project_plan":
                    raise OracleError("oracle.proposal_incomplete", [
                        "the project plan correction did not return kind=project_plan"])
        with self.graph.transaction():
            result = project_plan.materialize(
                self.graph, queue, head, project_id=root.id,
                repo_root=str(head.payload.get("repository_root") or ""), actor="agentos",
                requirements=requirements, groups=groups, source=f"planner:{conversation.id}")
            # The planning Conversation is settled with the plan, so no later reply
            # can plan the project again, and a crash replay finds the result.
            settled = self.graph.put_node("Conversation", {
                **dict(conversation.payload), "status": "delivered",
                "project_planned": {"project_id": root.id, "children": result["children"],
                                    "message": parsed.get("text", "")}},
                {"creator": "oracle", **({"planning_job": planning_job_id} if planning_job_id else {})})
            self.graph.put_edge(settled.id, conversation.id, "supersedes")
            self.graph.put_node("Event", {
                "kind": "oracle.project_planned", "conversation_id": settled.id,
                "project_id": root.id, "requirement_count": len(requirements),
                "children": [child["idea_id"] for child in result["children"]]},
                {"creator": "oracle", "model": str(conversation.payload.get("engine") or "")})
        return self._project_planned_view(settled)

    @staticmethod
    def _project_planned_view(conversation: Node) -> dict:
        planned = conversation.payload["project_planned"]
        return {"state": "PROJECT_PLANNED", "conversation_id": conversation.id,
                "idea_id": planned["project_id"], "project_id": planned["project_id"],
                "children": planned["children"], "message": planned.get("message", ""),
                "execution_role": conversation.payload.get("execution_role")}

    def _family_missions(self, idea_ids: set[str]) -> list[Node]:
        missions = {}
        for idea_id in idea_ids:
            for _, conversation in self.graph.neighbors(idea_id, edge_type="derived_from", direction="in"):
                if conversation.type != "Conversation":
                    continue
                for head in conversation_heads(self.graph, conversation):
                    for _, node in self.graph.neighbors(head.id, edge_type="proposes", direction="out"):
                        if node.type == "Mission":
                            missions[node.id] = node
        return list(missions.values())

    def _mission_state(self, mission_id: str) -> str | None:
        rows = self.graph.mission_rows(mission_id=mission_id, limit=1, tolerate_missing=True)
        return str(rows[0]["state"]) if rows else None

    def _canonical_mission(self, conversation: Node, parsed: dict, *,
                           planning_job_id: str | None = None) -> dict:
        proposed = dict(parsed.get("mission") or {})
        from ..planning_amendments import apply_scope
        proposed = apply_scope(proposed, conversation)
        if 'criterion_obligations' in proposed:
            from ..criterion_proof import normalize_authored
            try:
                proposed['criterion_obligations'] = normalize_authored(proposed['criterion_obligations'])
            except ValueError as error:
                raise OracleError('spec.proof_probe_json_invalid') from error
        if proposed.get("structure_growth_budget") is None:
            proposed.pop("structure_growth_budget", None)
        repository = dict(conversation.payload["repository"])
        # Observation overrides model-authored identity, always.
        proposed["repository"] = repository
        if proposed.get("heldout_acceptance") is None:
            proposed.pop("heldout_acceptance", None)
        else:
            # Bodies go to the private store now; validation and the digest
            # only ever see the id, bundle_digest and commands declaration.
            graph = self.graph if self is not None else None
            try:
                proposed["heldout_acceptance"] = retain_heldout_acceptance(
                    proposed["heldout_acceptance"],
                    state_root=getattr(graph, "state_root", None) or state_root(),
                    repository=repository.get("root") or ".")
            except HeldoutProposalError as error:
                raise OracleError("oracle.proposal_incomplete",
                                  [f"{error.code}: {error.detail}"
                                   if error.detail is not None else error.code]) from error
            except HeldoutBundleError as error:
                raise OracleError(error.code, error.detail) from error
        work_binding = conversation.payload.get("work_binding")
        if isinstance(work_binding, dict):
            proposed["work_binding"] = dict(work_binding)
        if proposed.get("covers") is None:
            proposed.pop("covers", None)
        proposed.update(idea_requirements.mission_fields(conversation.payload, parsed))
        dry_run = conversation.payload.get("planning_verification_dry_run")
        if isinstance(dry_run, dict):
            proposed["planning_verification_dry_run"] = dict(dry_run)
        interview = conversation.payload.get("planning_interview")
        if interview:
            proposed["planning_interview"] = {
                "question_batch": interview.get("question_batch"),
                "owner_answer": interview.get("owner_answer"),
                # Later rounds travel with the Mission so its digest covers
                # every question the owner (or the Brain) answered.
                **({"round": interview["round"],
                    "earlier": list(interview.get("earlier") or [])}
                   if interview.get("round") else {}),
            }
        observed_argv = (repository.get("canonical_verification") or {}).get("argv")
        is_agent_os = repository.get("slug") == "btmerr/agent-os-v1"
        if observed_argv and not is_agent_os:
            commands = [list(argv) for argv in proposed.get("verification_commands") or []]
            if list(observed_argv) not in commands:
                commands.append(list(observed_argv))
                coverage = proposed.get("criteria_coverage")
                if isinstance(coverage, list):
                    proposed["criteria_coverage"] = [*coverage, []]
            proposed["verification_commands"] = commands
        elif not is_agent_os:
            # Absence is policy, not permission to leak the home fallback into
            # a foreign mission. Preserve other focused proof the Oracle found.
            proposed["verification_commands"] = [
                list(argv) for argv in proposed.get("verification_commands") or []
                if list(argv) != AGENT_OS_CANONICAL_ARGV
            ]
        rebound_root = None
        if (parsed.get("proposal_source") == "model"
                and getattr(self, "graph", None) is not None):
            # Only readiness binds a retained candidate, from the reply's reference.
            retained = conversation.payload.get(spec_gate.RETAINED_REFERENCE)
            proposed.pop(spec_gate.RETAINED_FIELD, None)
            readiness_repairs = []
            if repository.get("slug") == "btmerr/agent-os-v1":
                # The base is bound before closure, validation and the digest,
                # so every mechanic below is read from the tree it names.
                bound, observation_root, base_repair = self._bind_observed_base(
                    conversation, repository, planning_job_id)
                if base_repair is not None:
                    rebound_root = observation_root
                repository = proposed["repository"] = dict(bound)
                proposed, readiness_repairs = spec_gate.close_planning_requirements(
                    proposed, graph=self.graph,
                    observation_root=observation_root, mechanics=True,
                    retained=retained)
                if base_repair is not None:
                    readiness_repairs = [dict(base_repair), *readiness_repairs]
                parsed["readiness_observation_root"] = observation_root
            elif retained is not None:
                proposed, readiness_repairs = spec_gate.close_retained_candidate(
                    proposed, retained)
            if readiness_repairs:
                parsed["planning_readiness_repairs"] = readiness_repairs
                proposed["planning_readiness_repairs"] = readiness_repairs
        # Explicit structured scope cannot be silently expanded by enrichment.
        # Readiness must request another amendment when these bounds are short.
        proposed = apply_scope(proposed, conversation)
        # An enrichment field, never a proposal-killer: repair the model's
        # criteria_coverage against the now-final verification_commands
        # before validate_mission_payload ever sees it. What gets repaired
        # or dropped is recorded on `parsed` (the proposal turn), never on
        # `proposed` (the digest-bound Mission payload returned below).
        # Gated on the explicit proposal_source flag _parse() stamps onto a
        # genuine model turn: owner-authored specs (import_spec) build
        # `parsed` by hand and never carry it, so an owner who wrote an
        # invalid criteria_coverage still sees oracle.proposal_incomplete
        # instead of a silently rewritten payload.
        if parsed.get("proposal_source") == "model":
            repaired_coverage, coverage_note = _repair_criteria_coverage(
                proposed.get("criteria_coverage"),
                proposed.get("success_criteria"),
                proposed.get("verification_commands"),
            )
            proposed["criteria_coverage"] = repaired_coverage
            if coverage_note is not None:
                parsed["criteria_coverage_repair"] = coverage_note
        # Caller authority wins over any model-authored role choice.
        proposed["execution_role"] = dict(conversation.payload.get("execution_role")
                                            or snapshot_role(phase="execution"))
        proposed.setdefault("why", parsed.get("text", ""))
        proposed.setdefault("network", False)
        # Structured Oracle turns always provide size_judgment. The fallback
        # keeps older stored/synthetic proposals canonicalizable.
        size = proposed.pop("size_judgment", None)
        if size not in SIZES:
            writable = list(proposed.get("writable_paths") or [])
            size = ("docs-only" if writable and all(
                path.lower().endswith((".md", ".txt")) or
                path.rstrip("/").split("/")[0] == "docs"
                for path in writable
            ) else "small-code")
        # Brian's explicit cockpit selection outranks the executor encoded by
        # the Oracle from his idea/reply. That text-directed executor in turn
        # outranks advisory routing; only the absence of both is automatic.
        requested = engine_mix_request(
            planning=str(conversation.payload["engine"]),
            execution=(conversation.payload.get("engine_mix") or {}).get("execution"),
            review=(conversation.payload.get("engine_mix") or {}).get("review"),
        )
        proposed_executor = proposed.pop("executor", None)
        cockpit_execution = requested["execution"] != AUTO
        directed_execution = proposed_executor is not None
        explicit_execution = cockpit_execution or directed_execution
        executor = (requested["execution"] if cockpit_execution else
                    proposed_executor if directed_execution else None)
        route = routing_snapshot(
            repository=repository,
            writable_paths=list(proposed.get("writable_paths") or []),
            size=size,
            executor=executor,
            planning_effort=proposed.pop("planning_effort", None),
            reviewer_tier=proposed.pop("reviewer_tier", None),
        )
        snapshotted = set(
            conversation.payload.get("available_execution_engines") or ())
        rejections = {}
        if self is not None:
            engines = getattr(self, "execution_engines", ())
            configured, rejections = set(engines), getattr(engines, "rejections", {})
            available = (
                snapshotted & configured if snapshotted else configured)
        else:
            available = snapshotted
        if not available and self is None:
            # Compatibility for legacy/synthetic Conversation records that
            # exercise canonicalization without a live Planner.
            available = {"codex", "claude", "grok", "opencode", "kimi", "hermes"}
        if explicit_execution and executor not in available:
            raise MissionError(
                "routing.owner_engine_unavailable", str(executor))
        explicit_review = requested["review"] != AUTO
        classification = classify_mission(proposed)
        ledger_rows = []
        score_rows = []
        routing_ledger = {}
        rows = []
        # Explicit roles do not use advisory rankings or predecessor escalation.
        # Keep eligibility, reviewer separation and model validation below intact.
        use_history = not (explicit_execution and explicit_review)
        if use_history and getattr(self, "graph", None) is not None:
            routing_ledger, ledger_rows, score_rows = _routing_history(self.graph)
        policy_doc = load_routing_policy()
        owner_settings = _trusted_owner_settings(
            self.graph if self is not None else None, conversation)
        owner_model = owner_settings.get("model")
        for field, key in _OWNER_SETTING_PAYLOAD_KEYS.items():
            if (field != "model" and conversation.payload.get(key) is not None
                    and field not in owner_settings):
                raise _owner_setting_untrusted(field, conversation.payload[key])
        if ("owner_execution_model" in proposed or
                (owner_model is None and (proposed.get("model") is not None
                 or conversation.payload.get("owner_execution_model") is not None))):
            raise MissionError("routing.owner_model_untrusted")
        if (owner_model is not None and proposed.get("model") is not None
                and proposed["model"] != owner_model):
            raise _owner_setting_conflict("model", proposed["model"], owner_model)
        for forged_key in ("owner_execution_effort", "owner_execution_host",
                           "owner_integrate_upstream"):
            if forged_key in proposed:
                raise _owner_setting_untrusted(forged_key, proposed[forged_key])
        # The remaining trusted owner settings: an Oracle echo must match the
        # retained value exactly (a mismatch is a typed conflict surfaced
        # before approval, never a silent substitution), and a non-null
        # claim without owner provenance is rejected outright. Null is the
        # spelled-out omission and carries no claim.
        trusted_effort = owner_settings.get("execution_effort")
        if (trusted_effort is not None
                and trusted_effort not in EXECUTION_EFFORTS):
            raise _owner_setting_invalid(
                "execution_effort", trusted_effort,
                f"one of {list(EXECUTION_EFFORTS)}")
        trusted_host = owner_settings.get("execution_host")
        if (trusted_host is not None
                and (not isinstance(trusted_host, str)
                     or not trusted_host.strip())):
            raise _owner_setting_invalid(
                "execution_host", trusted_host, "a non-empty host name")
        for field, trusted in (("execution_effort", trusted_effort), ("execution_host", trusted_host)):
            claimed = proposed.get(field)
            if claimed is None:
                proposed.pop(field, None)
                continue
            if trusted is None:
                if field == "execution_host":
                    raise _owner_setting_untrusted(field, claimed)
                continue  # Preserve the existing policy-effort echo/conflict check below.
            if claimed != trusted:
                raise _owner_setting_conflict(field, claimed, trusted)
            proposed.pop(field, None)
        if trusted_host is not None:
            proposed["execution_host"] = trusted_host
        resolution = resolve_routing(
            mission_class=classification["class"], policy=policy_doc,
            eligible_engines=sorted(available),
            # `inherit` means retain the pre-M2 risk/size recommendation, not
            # inherit the Oracle provider used for the planning conversation.
            planning_engine=str(route["selected"]["executor"]),
            owner_engine=str(executor) if explicit_execution else None,
            owner_model=owner_model,
            ledger_rows=ledger_rows,
            score_rows=score_rows,
            selection_key=getattr(conversation, "id", None),
            engine_slots=policy_mod.parse_engine_slots(
                policy_mod.get_string("engine.slots")),
            explicit_reviewer=requested["review"] if explicit_review else None,
            risk_tier=route["risk_tier"],
            rejected_engines=rejections,
            predecessor_context=(self._successor_routing_context(
                conversation, routing_ledger)
                if use_history and getattr(self, "graph", None) is not None else None),
        )
        requested_model, trusted_effort = _resolve_planning_execution(
            proposed, resolution, policy_doc, owner_settings, parsed.get("text", ""),
            owner_spec=conversation.payload.get("engine") == "owner_spec")
        # The single authoritative routing decision: composed once from the
        # M2 snapshot and M3 resolution above, never re-derived. Every
        # compatibility-facing value below (routing, engine, model,
        # execution_effort, mission_class, engine_mix, routing_rationale) is
        # a read-only projection of this one record — never a second,
        # independently-reasoned winner rationale.
        # The v2 routing-decision validator predates escalation and permits
        # policy/ledger divergence reasons only.  Preserve that established
        # field-level contract while recording escalation as the authoritative
        # top-level winner and in its evidence.  A successor can therefore be
        # validated today without inventing a new schema or compatibility
        # path, while consumers that decide routing read ``winning_rule``.
        composition_resolution = (
            {**resolution, "winning_rule": "qualified-ledger"}
            if resolution["winning_rule"] == "escalation" else resolution
        )
        if trusted_effort is not None and resolution["execution_effort"] is None:
            raise MissionError("routing.execution_effort_not_honored", {
                "field": "execution_effort", "requested": trusted_effort,
                "engine": resolution["engine"], "selected_effort": None,
                "remedy": "This engine has no configurable execution effort; omit the setting or select a supported engine."})
        decision = compose_routing_decision(
            snapshot=route, resolution=composition_resolution,
            mission_class=classification["class"], policy=policy_doc,
            owner_execution_effort=trusted_effort)
        if resolution["winning_rule"] == "escalation":
            decision["winning_rule"] = "escalation"
        proposed["routing_decision"] = decision
        proposed["routing"] = {
            "risk_tier": decision["risk_tier"], "size": decision["size"],
            "recommended": {key: decision["recommended"][key] for key in
                            ("executor", "planning_effort", "reviewer_tier")},
            "selected": {key: decision["selected"][key] for key in
                        ("executor", "planning_effort", "reviewer_tier")},
            "overrides": {key: decision["reasons"][key] == "owner-directive"
                         for key in ("executor", "planning_effort", "reviewer_tier")},
        }
        # Engine/model/effort are the digest-bound M2 execution selection.
        proposed["engine"] = decision["selected"]["executor"]
        proposed["model"] = decision["model"]
        proposed["execution_effort"] = decision["selected"]["execution_effort"]
        # A deterministic fallback is only an annotatable FALLBACK when the
        # selection is auto AND actually diverges from the recommendation —
        # exactly when the decision's own executor reason is
        # "deterministic-fallback" (never "unchanged", never
        # "owner-directive"). The validator (mission.validate_mission)
        # refuses a reason under explicit mode, and refuses auto_fallback
        # whose recommended and selected engines coincide — both shapes
        # occurred live once every routing candidate was quota-dark
        # (2026-08-18: kimi+codex dark made the router recommend the
        # fallback engine itself, and every submit_spec 500'd on the
        # planner's own mix).
        deterministic_fallback = decision["reasons"]["executor"] == "deterministic-fallback"
        proposed["engine_mix"] = {
            "planning": requested["planning"],
            "execution": proposed["engine"],
            "execution_mode": ("explicit" if explicit_execution else
                               "auto_fallback" if deterministic_fallback
                               else AUTO),
            "execution_fallback_reason": (
                f"policy recommended executor {decision['recommended']['executor']}; "
                f"using configured adapter {proposed['engine']} as deterministic fallback"
                if deterministic_fallback else None),
            "review": requested["review"] if explicit_review else None,
            "review_mode": "explicit" if explicit_review else AUTO,
        }
        proposed["engine_mix"].update(requested_model)
        limits = dict(proposed.get("limits") or {})
        limits.setdefault("timeout_seconds", 3600)
        limits.setdefault("max_files", max(8, 2 * len(proposed.get("writable_paths", []))))
        limits.setdefault("max_diff_lines", 3000)
        proposed["limits"] = limits
        delivery = dict(proposed.get("delivery") or {})
        # delivery.integrate_upstream is an owner-only permission: the
        # trusted value (true OR explicit false) is re-applied from
        # conversation provenance, a null claim is omission, and any
        # other claim needs matching owner provenance or it is a typed
        # conflict/untrusted rejection — never a silent default.
        trusted_integrate = owner_settings.get("integrate_upstream")
        if "integrate_upstream" in delivery:
            claimed_integrate = delivery.pop("integrate_upstream")
            if claimed_integrate is not None:
                if "integrate_upstream" not in owner_settings and claimed_integrate is True:
                    raise _owner_setting_untrusted(
                        "delivery.integrate_upstream", claimed_integrate)
                if "integrate_upstream" not in owner_settings and claimed_integrate is False:
                    delivery["integrate_upstream"] = False  # Restating the default grants nothing.
                elif claimed_integrate != trusted_integrate:
                    raise _owner_setting_conflict(
                        "delivery.integrate_upstream",
                        claimed_integrate, trusted_integrate)
        if "integrate_upstream" in owner_settings:
            delivery["integrate_upstream"] = trusted_integrate
        delivery.setdefault("title", str(proposed.get("goal", "Agent OS mission"))[:100])
        delivery.setdefault("base_branch", repository["base_branch"])
        proposed["delivery"] = delivery
        proposed.setdefault("risks", [])
        proposed["mission_class"] = decision["mission_class"]
        proposed["mission_class_version"] = classification["classifier_version"]
        proposed["routing_rationale"] = {
            "classifier_version": classification["classifier_version"],
            "class_evidence": classification["evidence"],
            "engine": decision["selected"]["executor"],
            "model": decision["model"],
            "execution_effort": decision["selected"]["execution_effort"],
            "winning_rule": ("qualified-ledger"
                             if decision["winning_rule"] == "escalation"
                             else decision["winning_rule"]),
            "evidence": decision["evidence"],
            "executor_authority": {"selected": decision["selected"]["executor"],
                "mode": "explicit" if explicit_execution else "auto",
                "controlling": "owner-directive" if explicit_execution else
                               decision["winning_rule"]},
            "owner_authority": {"explicit": explicit_execution,
                                "requested_engine": executor},
            "reviewer_independence": {"explicit_reviewer":
                                      requested["review"] if explicit_review else None},
        }
        base_impact = conversation.payload.get("planning_impact")
        selected_dossier = conversation.payload.get("planning_impact_dossier")
        # Impact guidance is graph-observed authority. Without a graph
        # (validation/digest callers invoke _canonical_mission with no
        # instance) there is no impact to compute and the Mission stays
        # valid without it — never dereference a missing graph.
        graph = getattr(self, "graph", None)
        # A rebound base reads impact from its own tree; the conversation's
        # dossier is bound to the base it replaced.
        if (rebound_root is not None or not isinstance(base_impact, dict)) and graph is not None:
            observation_root = rebound_root or (
                str((conversation.payload.get("planning_snapshot") or {}).get(
                    "snapshot_root") or repository.get("root") or ""))
            computed = planning_impact_snapshot(
                graph, repository, repo_root=observation_root)
            selected_dossier = computed.pop("_selected_envelope", None)
            base_impact = computed
        if isinstance(selected_dossier, dict):
            proposed["impact_dossier"] = selected_dossier
        else:
            # A model-authored or stale dossier can never smuggle itself in.
            proposed.pop("impact_dossier", None)
        if isinstance(base_impact, dict):
            proposed["planning_impact"] = _proposal_impact_snapshot(
                base_impact, proposed,
                owner_text=_owner_turn_text(conversation),
                owner_authored=(str(conversation.payload.get("engine")) ==
                                "owner_spec"),
            )
        return proposed

    def _resume_turn(self, transport: OracleTransport, *, prompt: str, thread_id, replay,
                     conversation_id: str, planning_job_id: str | None = None, **kwargs):
        """Resume ``thread_id``; when that session is gone on this host, send the
        same prompt to a fresh session after ``replay()``, the conversation so far.

        A correction can arrive minutes after the turn it corrects, by which
        time the worker may have lost the session (2026-10-29: C09's readiness
        correction failed "No conversation found" and spent a planning attempt).
        Without ``replay`` the failure stands.

        With ``replay`` a Fly turn whose session host stays busy (a Build
        holds that Machine) gives it up after SESSION_AFFINITY_SECONDS when
        another eligible host is free; the fresh session takes that host.
        """
        from .remote_turn import session_key, session_replay
        with session_replay(enabled=bool(thread_id) and replay is not None):
            try:
                return self._turn(transport, prompt=prompt, thread_id=thread_id, **kwargs)
            except OracleError as exc:
                if not thread_id or replay is None or not _thread_lost(exc):
                    raise
                self.graph.put_node("Event", {
                    "kind": "oracle.session_lost", "conversation_id": conversation_id,
                    "engine": transport.engine_id, "thread_id": thread_id,
                    "session_key": session_key(transport.engine_id, thread_id),
                    "planning_job_id": planning_job_id,
                }, {"creator": "oracle", "model": transport.engine_id})
                return self._turn(transport, prompt=replay() + "\n\n" + prompt, thread_id=None, **kwargs)

    def _turn(self, transport: OracleTransport, **kwargs):
        """Run one authoritative Oracle effort.

        Every planning turn — from `start` and `reply` alike — routes through
        here, so this is the single point that records the durable
        reply-schema pass/fail outcome that governs learned planning
        eligibility (engine_health.record_planning_schema_event).

        A reply that misses the envelope schema gets one repair hop on the
        same provider thread: the model is told the exact mismatch and asked
        to resend its decision as a valid envelope. The slip is still
        recorded against the engine; only the ten-minute turn is not thrown
        away (four such losses on 2026-10-27 alone). Without a thread to
        resume there is nothing to repair, so the failure stands.
        """
        try:
            turn = transport.run_turn(schema=TURN_SCHEMA, **kwargs)
        except OracleError as exc:
            if exc.code != "oracle.reply_schema_invalid":
                raise
            record_planning_schema_event(
                self.graph, transport.engine_id, passed=False)
            repair = _schema_repair_turn(exc.detail)
            if repair is None:
                raise
            try:
                turn = transport.run_turn(
                    schema=TURN_SCHEMA, **{**kwargs, **repair})
            except OracleError as again:
                if again.code == "oracle.reply_schema_invalid":
                    record_planning_schema_event(
                        self.graph, transport.engine_id, passed=False)
                raise
        record_planning_schema_event(
            self.graph, transport.engine_id, passed=True)
        return turn

    def _look_then_decide(self, transport, *, prompt: str, template,
                          planning_root: Path, engine: str,
                          check_conversation,
                          context_ref: dict | None = None,
                          planning_job_id: str | None = None,
                          thread_id: str | None = None, earlier=None,
                          **turn_kwargs):
        """Run one planning effort through the look-then-decide loop.

        A kind="sense" reply is answered by a bounded, read-only look at the
        planning root (every look is one durable oracle.sense Event and one
        recorded turn), and the thread continues until the model decides or
        the budget runs out. Returns the deciding parse, its provider turn,
        every (parsed, turn, prompt, prompt_ref) hop in order, and the
        observation records.

        A resumed session that is gone on the worker continues in a fresh
        one with ``earlier()`` (the conversation before this effort) and the
        hops so far (2026-10-31: a Fly worker lost the session between a
        look and its observation, and the Idea lost a planning attempt).
        """
        from ..brain_senses import BrainSenses
        senses = BrainSenses(repo_root=planning_root, graph=self.graph)
        turn_kwargs = {**turn_kwargs, "conversation_id": check_conversation.id,
                       "planning_job_id": planning_job_id}
        turn = self._resume_turn(transport, prompt=prompt, thread_id=thread_id,
                                 replay=earlier, **turn_kwargs)
        parsed = self._parse(turn.message)
        hops = [(parsed, turn, prompt, assembled_ref(template, prompt,
                 **({"context": context_ref} if context_ref is not None else {})))]
        observations: list[dict] = []
        checks_used = sum(
            1 for _ in self.graph.iter_events_with_kind_prefix(
                kind_prefix="oracle.check",
                payload_equals={"kind": "oracle.check",
                                "planning_job_id": planning_job_id})
        ) if planning_job_id else 0
        demanded = False
        while parsed["kind"] in {"sense", "check"}:
            if parsed["kind"] == "check":
                if checks_used >= PLANNER_CHECK_BUDGET:
                    result = "check budget used, publish or ask"
                else:
                    result = self._check_for_planning(
                        check_conversation, parsed, engine=engine,
                        planning_job_id=planning_job_id)
                    checks_used += 1
                follow = _CHECK_RESULT_PROMPT.format(result=result)
                turn = self._resume_turn(
                    transport, prompt=follow, thread_id=turn.thread_id,
                    replay=lambda: _hops_replay(hops, earlier), **turn_kwargs)
                parsed = self._parse(turn.message)
                hops.append((parsed, turn, follow,
                             assembled_ref(CHECK_RESULT_TEMPLATE, follow)))
                continue
            if len(observations) >= PLANNER_SENSE_BUDGET:
                if demanded:
                    raise OracleError("oracle.sense_budget_exhausted",
                                      {"engine": engine,
                                       "budget": PLANNER_SENSE_BUDGET})
                # One demand to decide from what it has seen before the plan
                # is lost (2026-10-29: E03 spent a planning attempt on a fifth look).
                demanded = True
                decide = _SENSE_DECIDE_PROMPT.format(budget=PLANNER_SENSE_BUDGET)
                turn = self._resume_turn(transport, prompt=decide, thread_id=turn.thread_id,
                                         replay=lambda: _hops_replay(hops, earlier), **turn_kwargs)
                parsed = self._parse(turn.message)
                hops.append((parsed, turn, decide,
                             assembled_ref(SENSE_DECIDE_TEMPLATE, decide)))
                continue
            record = self._observe_for_planning(
                senses, parsed.get("sense") or {}, engine=engine,
                planning_root=planning_root, planning_job_id=planning_job_id)
            observations.append(record)
            follow_fields = dict(
                index=len(observations), budget=PLANNER_SENSE_BUDGET,
                sense=record["sense"], arguments=json.dumps(record["args"]),
                exit_code=record["exit_code"],
                truncated=", truncated" if record["truncated"] else "",
                output=record["output"],
                remaining=PLANNER_SENSE_BUDGET - len(observations))
            follow = _SENSE_OBSERVATION_PROMPT.format(**follow_fields)
            turn = self._resume_turn(transport, prompt=follow, thread_id=turn.thread_id,
                                     replay=lambda: _hops_replay(hops, earlier), **turn_kwargs)
            parsed = self._parse(turn.message)
            from ..context_assembly import assemble, format_sections, measured
            _, follow_context = assemble(format_sections(
                _SENSE_OBSERVATION_PROMPT, follow_fields, source=f"sense:{record['sense']}",
                category="tool_request", field_categories={"output": "tool_results"}), phase="planning")
            follow_context["upstream_truncated"] = record["truncated"]
            follow_context["tool_result"] = {
                "returned_bytes": measured(len(record["output"].encode("utf-8"))),
                "supplied_bytes": measured(len(record["output"].encode("utf-8")))}
            hops.append((parsed, turn, follow,
                         assembled_ref(SENSE_OBSERVATION_TEMPLATE, follow,
                                       context=follow_context)))
        return parsed, turn, hops, observations

    def _check_for_planning(self, conversation, parsed: dict, *, engine: str,
                            planning_job_id: str | None) -> str:
        """Preview publication validation and readiness, writing only its Event."""
        try:
            # A preview cannot claim the publication path's serve-skew retry.
            mission = self._validated_mission(conversation, parsed, None)
            verdict = self._readiness_verdict(mission, parsed)
            result = {"checks": [
                {key: finding.get(key) for key in
                 ("id", "status", "severity", "remedy")}
                for finding in verdict.get("checks") or []]}
        except OracleError as error:
            if error.code != "oracle.proposal_incomplete":
                raise
            result = {"problems": error.detail}
        self.graph.put_node("Event", {
            "kind": "oracle.check", "engine": engine,
            "planning_job_id": planning_job_id, "result": result,
        }, {"creator": "oracle", "model": engine})
        return json.dumps(result)

    def _observe_for_planning(self, senses, request, *, engine: str,
                              planning_root: Path,
                              planning_job_id: str | None) -> dict:
        """Execute one sense request; a refusal is itself an observation."""
        from ..brain_senses import SenseError
        sense = str(request.get("sense") or "")
        args = {key: value for key, value in dict(request).items()
                if key != "sense" and value is not None}
        try:
            if sense not in PLANNER_SENSE_NAMES:
                raise SenseError("sense.unknown", sense)
            result = senses.observe(sense, args)
            record = {"sense": sense, "args": args, "output": result.output,
                      "exit_code": result.exit_code,
                      "truncated": bool(result.truncated), "refused": None}
        except SenseError as exc:
            record = {"sense": sense, "args": args,
                      "output": f"refused: {exc.code} {exc.detail}"[:500],
                      "exit_code": None, "truncated": False,
                      "refused": exc.code}
        self.graph.put_node("Event", {
            "kind": SENSE_EVENT_KIND, "engine": engine,
            "repo_root": planning_root.as_posix(),
            "sense": sense, "args": args, "exit_code": record["exit_code"],
            "truncated": record["truncated"], "refused": record["refused"],
            "chars": len(record["output"]),
            **({"planning_job_id": planning_job_id} if planning_job_id else {}),
        }, {"creator": "oracle", "model": engine})
        return record

    def _parse(self, message: str) -> dict:
        from .transport import extract_json
        parsed = _planning_reply_envelope(extract_json(message), TURN_SCHEMA)
        if parsed.get("kind") not in ("message", "proposal",
                                      "already_satisfied", "sense", "check",
                                      "project_plan"):
            # Name what the reply did contain, so the failure is diagnosable
            # without the stream: at most 20 keys, the kind repr capped.
            keys = sorted(str(key) for key in parsed)[:20]
            kind = repr(parsed.get("kind"))[:60]
            raise OracleError("oracle.turn_shape_invalid",
                              f"keys={keys} kind={kind}")
        follow_ups = parsed.get("follow_ups")
        if follow_ups is not None and (
                not isinstance(follow_ups, list) or len(follow_ups) > 5
                or any(not isinstance(item, dict) or set(item) != {"text"}
                       or not isinstance(item["text"], str)
                       or not item["text"].strip() for item in follow_ups)):
            raise OracleError("oracle.turn_shape_invalid", "invalid follow_ups")
        try:
            parsed["requirements"] = idea_requirements.coerce(parsed.get("requirements"))
        except idea_requirements.RequirementsError as exc:
            raise OracleError("oracle.turn_shape_invalid", exc.code) from exc
        if parsed.get("groups") is not None and not isinstance(parsed["groups"], list):
            raise OracleError("oracle.turn_shape_invalid", "invalid groups")
        mission = parsed.get("mission")
        covers = mission.get("covers") if isinstance(mission, dict) else None
        if covers is not None and (not isinstance(covers, list) or any(
                not isinstance(item, str) for item in covers)):
            raise OracleError("oracle.turn_shape_invalid", "invalid covers")
        # Explicit source flag: only a genuine model turn parsed here is
        # eligible for the criteria_coverage repair in _canonical_mission.
        # Owner-authored specs (import_spec) build `parsed` by hand and
        # never pass through this method, so they never carry the flag.
        parsed["proposal_source"] = "model"
        return parsed

    def _transport(self, engine: str) -> OracleTransport:
        transport = self.transports.get(engine)
        if transport is None:
            raise OracleError("oracle.unknown_engine", engine)
        return transport


def _rebased_payload(mission_payload: dict, repository: dict) -> dict:
    """A proposal moved onto a newly observed base, with its contract recompiled.

    The contract binds repository observations (README.md@<base>), so the old
    one is dropped and compiled again for the new base. Keeping it made every refreshed spec fail approval with
    obligation_contract.contract_mismatch (2026-10-08).
    """
    rebased = {**mission_payload, "repository": repository}
    binding = rebased.get(spec_gate.RETAINED_FIELD)
    if isinstance(binding, dict):
        # The retained diff is measured from the base; a new base measures it again.
        rebased, repairs = spec_gate.close_retained_candidate(rebased, binding)
        if repairs:
            rebased["planning_readiness_repairs"] = [
                *(rebased.get("planning_readiness_repairs") or []), *repairs]
    rebased.pop("obligation_contract", None)
    # Recompile for the new base here: a refreshed spec reaches publication
    # without crossing composition again, and approval refuses one with no
    # contract (approve.obligation_contract_invalid).
    if isinstance(repository, dict) and all(
            isinstance(rebased.get(field), list) for field in _OBLIGATION_LIST_FIELDS):
        from ..mission import compile_mission_obligations
        compile_mission_obligations(rebased)
    return rebased


_OBLIGATION_LIST_FIELDS = ("writable_paths", "included_scope", "excluded_scope",
                           "success_criteria", "verification_commands")


def observe_repository(root: Path) -> dict:
    """Repository identity from observation, never from the model."""
    root = root.resolve()
    if not (root / ".git").exists():
        raise OracleError("repository.not_git", root.as_posix())

    def git(*args: str) -> str:
        result = subprocess.run(
            ["/usr/bin/git", *args], cwd=root, env=_GIT_ENV,
            capture_output=True, text=True, check=False,
        )
        if result.returncode != 0:
            raise OracleError("repository.git_failed", args)
        return result.stdout.strip()

    branch_result = subprocess.run(
        ["/usr/bin/git", "symbolic-ref", "--short", "HEAD"], cwd=root,
        env=_GIT_ENV, capture_output=True, text=True, check=False,
    )
    if branch_result.returncode == 0:
        branch = branch_result.stdout.strip()
    else:
        # Only a valid detached HEAD is accepted. This explicit short-revision
        # check preserves typed failures for unborn and corrupt repositories.
        git("rev-parse", "--short", "HEAD")
        branch = None
    base_commit = git("rev-parse", "HEAD")
    tree_digest = git("rev-parse", "HEAD^{tree}")
    slug = None
    remote = subprocess.run(
        ["/usr/bin/git", "remote", "get-url", "origin"], cwd=root, env=_GIT_ENV,
        capture_output=True, text=True, check=False,
    )
    if remote.returncode == 0:
        slug = github_slug(remote.stdout)
    return {
        "root": root.as_posix(),
        "base_branch": branch,
        "base_commit": base_commit,
        "tree_digest": tree_digest,
        "slug": slug,
        "canonical_verification": canonical_verification(root, base_commit, slug),
    }
