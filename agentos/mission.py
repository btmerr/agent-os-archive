"""The canonical Mission payload and the one-digest authority model."""

from __future__ import annotations

import copy
import ipaddress
import json
import math
import re
from pathlib import PurePosixPath

from .ids import content_digest
from .routing import (
    RISK_TIERS, SIZES, RoutingDecisionError, evidence_risk_tier,
    recommendation, validate_routing_decision,
)

# The graph's current declared epoch (agentos/doctor.py's current_epoch(),
# authoritative from the genesis Decision). Bump this the same change that
# performs the epoch cut; tests/test_sunsets.py's epoch-gated sunsets (the
# M1/M2 routing compatibility reader below) compare their introducing epoch
# against this constant.
CURRENT_GRAPH_EPOCH = 2

_REQUIRED_FIELDS = (
    "goal", "outcome", "included_scope", "excluded_scope", "writable_paths",
    "repository", "verification_commands", "network", "engine", "limits",
    "delivery", "success_criteria",
    "routing", "engine_mix",
)
_REQUIRED_REPOSITORY = ("root", "base_branch", "base_commit")
_REQUIRED_LIMITS = ("timeout_seconds", "max_files", "max_diff_lines")

STRUCTURE_GROWTH_FILE_MEASURES = ("loc", "high_cc_mass")
STRUCTURE_GROWTH_REPOSITORY_MEASURE = "near_clone_lines"

# The engine mixer: which engine plans, which executes, which reviews first.
# `execution` mirrors the legacy `engine` field and routing's selected
# executor; `review` is the PREFERRED reviewer (null when the overseer's
# existing independent-review order decides).
_ENGINE_MIX_KEYS = ("planning", "execution", "execution_mode",
                    "execution_fallback_reason", "review", "review_mode")
ENGINE_MIX_MODES = ("auto", "auto_fallback", "explicit")
# grok narrates instead of returning verdicts; OpenCode's provider is
# host-selected and unobservable; Kimi is explicitly barred from review;
# muse (added 2026-08-06) is a new engine with unproven verdict quality —
# same precedent as grok/opencode/kimi. None can honestly hold the
# independent-review seat. All remain full executors. Mirrors the reviewer
# exclusions applied at runtime. Promoting any of them to review-eligible is
# a recorded owner decision, not automatic.
REVIEW_INELIGIBLE_ENGINES = ("grok", "opencode", "kimi", "muse")
# muse (added 2026-08-06) is executor and Brain-Oracle only — same by-design
# reason as its review exclusion above. It never holds the planning seat.
# opencode (2026-08-21 V4 Pro pin) is a hang-proof cheap executor: Brain
# still registers OpenCodeOracleTransport, but the mixer planning seat is a
# separate gate and stays closed. This is the declared half of planning
# eligibility; the learned half (an engine that has just proven it cannot
# hold the reply schema) lives in engine_health's durable per-engine
# schema-outcome record and is combined with this list at the call sites
# that need the full picture.
PLANNING_INELIGIBLE_ENGINES = ("muse", "opencode")
AUTO = "auto"

AUTHORITY_ENVELOPE_DIMENSIONS = (
    "writable_data", "readable_data", "network_destinations",
    "package_channels", "credentials_identity", "external_mutations",
    "data_flows", "irreversible_consequences",
)
_AUTHORITY_ENVELOPE_ENTRY_KEYS = ("granted", "enforced", "rationale")
_NETWORK_DESTINATION_KEYS = ("destination", "enforced", "rationale")
NETWORK_HOSTNAME_ADVISORY_RATIONALE = (
    "sandbox-exec cannot enforce hostname destinations; only literal IP and "
    "localhost/loopback destinations are kernel-enforced"
)
NETWORK_LITERAL_ENFORCED_RATIONALE = (
    "literal IP destination is kernel-enforced by sandbox-exec"
)
NETWORK_LOOPBACK_ENFORCED_RATIONALE = (
    "localhost/loopback destination is kernel-enforced by sandbox-exec"
)

OBLIGATION_CONTRACT_VERSION = "mission-obligations.v1"
OBLIGATION_STATUS = "unobserved"
OBLIGATION_SOURCE_CLASSES = (
    "criterion", "included_scope", "excluded_scope", "authority_dimension",
    "repository_constraint", "verification_mapping",
)
OBLIGATION_SCOPES = (
    "outcome", "included", "excluded", "authority", "repository",
    "verification",
)
OBLIGATION_ENFORCEMENT_CLASSES = (
    "mechanical", "verification", "review", "owner_observed",
)
OBLIGATION_EVIDENCE_SHAPES = (
    "scope_observation", "command_result", "binding_review_verdict",
    "owner_or_device_observation", "repository_constraint_observation",
    "host_command_result", "live_probe_result",
)
_OBLIGATION_KEYS = (
    "id", "source_text", "source_digest", "source_class", "scope",
    "enforcement_class", "required_evidence_shape", "status",
    "structured_reference", "override_rationale",
)
_OBLIGATION_SOURCE_ORDER = {
    value: index for index, value in enumerate(OBLIGATION_SOURCE_CLASSES)
}


class MissionError(RuntimeError):
    def __init__(self, code: str, detail: object = None) -> None:
        self.code = code
        self.detail = detail
        super().__init__(code + (f": {detail}" if detail is not None else ""))


def structure_growth_budget_problems(value: object) -> list[str]:
    """Validate the only structure-growth authority a Mission may carry."""
    problem = "invalid:structure_growth_budget"
    if (not isinstance(value, dict)
            or set(value) != {"files", STRUCTURE_GROWTH_REPOSITORY_MEASURE}
            or not isinstance(value.get("files"), list)):
        return [problem]
    near_clone_lines = value.get(STRUCTURE_GROWTH_REPOSITORY_MEASURE)
    if (near_clone_lines is not None
            and (isinstance(near_clone_lines, bool)
                 or not isinstance(near_clone_lines, int)
                 or near_clone_lines < 0)):
        return [problem]
    seen: set[str] = set()
    for entry in value["files"]:
        if (not isinstance(entry, dict)
                or set(entry) != {"path", *STRUCTURE_GROWTH_FILE_MEASURES}):
            return [problem]
        path = entry.get("path")
        if (not isinstance(path, str) or not path or "\\" in path
                or PurePosixPath(path).is_absolute()
                or PurePosixPath(path).as_posix() != path
                or any(part in ("", ".", "..") for part in path.split("/"))
                or (len(path) >= 2 and path[0].isalpha() and path[1] == ":")
                or path in seen):
            return [problem]
        seen.add(path)
        loc = entry.get("loc")
        high_cc_mass = entry.get("high_cc_mass")
        if (isinstance(loc, bool) or not isinstance(loc, int) or loc < 0
                or isinstance(high_cc_mass, bool)
                or not isinstance(high_cc_mass, (int, float))
                or not math.isfinite(high_cc_mass) or high_cc_mass < 0):
            return [problem]
    if not value["files"] and near_clone_lines is None:
        return [problem]
    return []


def structure_growth_budget_entries(value: object) -> list[dict[str, object]]:
    """Project a validated budget into stable named measure entries."""
    if structure_growth_budget_problems(value):
        return []
    budget = value
    entries = [
        {"subject": item["path"], "measure": measure,
         "approved_delta": item[measure]}
        for item in budget["files"]
        for measure in STRUCTURE_GROWTH_FILE_MEASURES
    ]
    if budget[STRUCTURE_GROWTH_REPOSITORY_MEASURE] is not None:
        entries.append({
            "subject": "repo", "measure": STRUCTURE_GROWTH_REPOSITORY_MEASURE,
            "approved_delta": budget[STRUCTURE_GROWTH_REPOSITORY_MEASURE],
        })
    return entries


def structure_growth_budget_findings(
    payload: dict[str, object],
) -> list[dict[str, object]]:
    """Owner-visible, one-per-delta approval advisories."""
    return [{
        "code": "structure_growth_budget",
        "name": f"structure_growth_budget.{entry['subject']}.{entry['measure']}",
        "severity": "advisory",
        **entry,
        "message": (
            f"approved structure growth budget: {entry['subject']} "
            f"{entry['measure']} delta <= {entry['approved_delta']}; "
            "all unbudgeted structure measures remain ratcheted"
        ),
    } for entry in structure_growth_budget_entries(
        payload.get("structure_growth_budget"))]


class Scout:
    """Scout: read-only repository exploration.

    A Scout mission explores exactly one repository and records exactly one
    Evidence report — a decision table or an options map — describing what
    it found. It never writes to the repository and never reaches the
    network. Both guarantees are enforced structurally: an empty
    ``writable_paths``, ``network: false``, and
    ``containment_profile == CONTAINMENT_PROFILE`` below, checked by
    ``validate_mission_payload`` (this module), ``spec_gate``, and
    ``verification_preflight`` — never by reading the specification's prose.

    Prose is not scanned. An earlier design considered blocking a
    specification whose goal or outcome text merely *mentions* external
    research — "check the changelog", "review the RFC" — on the theory that
    such language signals an intent to reach outside the repository. That
    approach was rejected: prose is not evidence of behavior, keyword
    scanning is trivially defeated by paraphrase, and it would punish a
    Scout mission for describing its subject matter in ordinary English. A
    Scout that only reads this repository and writes one report is safe
    regardless of what its prose says; a Scout that somehow reached the
    network is caught by ``network: false`` and the containment profile,
    never by a sentence about "the changelog".

    The report contract in ``agentos.scout`` is therefore the enforcement
    point for "no external evidence", not the specification: every evidence
    reference in a recorded report must be a plain repository-relative POSIX
    path that stays inside this repository after normalization (see
    ``agentos.scout.reference_problem``). A URL, an absolute path, a
    home-directory path, a traversal, or a drive spelling is refused there,
    mechanically, every time a report is recorded — regardless of what the
    mission's prose promised.
    """

    DELIVERABLE_CLASS = "scout"
    CONTAINMENT_PROFILE = "scout-read-only"
    REPORT_SCHEMA = "scout-report.v1"
    REPORT_KINDS = ("decision-table", "options-map")

    @staticmethod
    def is_scout(payload: dict[str, object]) -> bool:
        return (isinstance(payload, dict)
                and payload.get("deliverable_class") == Scout.DELIVERABLE_CLASS)

    @staticmethod
    def containment_problems(payload: dict[str, object]) -> list[str]:
        """Structural facts a Scout mission must declare.

        The single source both approval-time payload validation
        (``validate_mission_payload`` below) and the readiness checks in
        ``spec_gate`` and ``verification_preflight`` consume, so all three
        enforcement points cannot drift from one another.
        """
        problems: list[str] = []
        if payload.get("containment_profile") != Scout.CONTAINMENT_PROFILE:
            problems.append("invalid:containment_profile")
        writable_paths = payload.get("writable_paths")
        if not isinstance(writable_paths, list) or writable_paths:
            problems.append("invalid:writable_paths")
        network = payload.get("network")
        if not isinstance(network, bool) or network:
            problems.append("invalid:network")
        return problems


def _requested_model_problems(mix: dict, payload: dict) -> list[str]:
    if "requested_model" not in mix:
        return []
    requested = mix["requested_model"]
    if not isinstance(requested, str) or not requested:
        return ["invalid:engine_mix.requested_model"]
    if requested != payload.get("model"):
        return ["invalid:engine_mix.requested_model_mismatch"]
    return []


def _engine_mix_problems(payload: dict[str, object]) -> list[str]:
    """Cross-field consistency for the three-phase mix.

    The mix is digest-bound, so it must agree with the two places the
    executor is already recorded: the legacy `engine` field and the routing
    snapshot. Disagreement means a tampered or hand-assembled payload.
    """
    mix = payload.get("engine_mix")
    if (not isinstance(mix, dict)
            or set(mix) - {"requested_model"} != set(_ENGINE_MIX_KEYS)):
        return ["invalid:engine_mix"]
    problems = _requested_model_problems(mix, payload)
    if not isinstance(mix["planning"], str) or not mix["planning"]:
        problems.append("invalid:engine_mix.planning")
    if not isinstance(mix["execution"], str) or not mix["execution"]:
        problems.append("invalid:engine_mix.execution")
    elif mix["execution"] != payload.get("engine"):
        problems.append("invalid:engine_mix.execution_engine_mismatch")
    else:
        routing = payload.get("routing")
        if isinstance(routing, dict) and isinstance(routing.get("selected"), dict) \
                and routing["selected"].get("executor") != mix["execution"]:
            problems.append("invalid:engine_mix.execution_routing_mismatch")
    if mix["execution_mode"] not in ENGINE_MIX_MODES:
        problems.append("invalid:engine_mix.execution_mode")
    if mix["review_mode"] not in (AUTO, "explicit"):
        problems.append("invalid:engine_mix.review_mode")
    if mix.get("execution_mode") == "explicit":
        routing = payload.get("routing")
        overrides = routing.get("overrides") if isinstance(routing, dict) else None
        if not isinstance(overrides, dict) or overrides.get("executor") is not True:
            problems.append("invalid:engine_mix.execution_mode")
        if mix.get("execution_fallback_reason") is not None:
            problems.append("invalid:engine_mix.execution_fallback_reason")
    elif mix.get("execution_mode") == "auto_fallback":
        routing = payload.get("routing")
        recommended = routing.get("recommended") if isinstance(routing, dict) else None
        overrides = routing.get("overrides") if isinstance(routing, dict) else None
        reason = mix.get("execution_fallback_reason")
        if (not isinstance(reason, str) or not reason.strip()
                or not isinstance(recommended, dict)
                or recommended.get("executor") == mix.get("execution")
                or not isinstance(overrides, dict)
                or overrides.get("executor") is not False
                or str(recommended.get("executor")) not in reason
                or str(mix.get("execution")) not in reason):
            problems.append("invalid:engine_mix.execution_fallback_reason")
    elif mix.get("execution_fallback_reason") is not None:
        problems.append("invalid:engine_mix.execution_fallback_reason")
    if mix.get("review_mode") == AUTO:
        if mix["review"] is not None:
            problems.append("invalid:engine_mix.review")
    elif mix.get("review_mode") == "explicit":
        if not isinstance(mix["review"], str) or not mix["review"]:
            problems.append("invalid:engine_mix.review")
        elif mix["review"] in REVIEW_INELIGIBLE_ENGINES:
            problems.append("invalid:engine_mix.review_ineligible")
        elif mix["review"] == mix.get("execution"):
            problems.append("invalid:engine_mix.review_matches_execution")
    return problems


def mission_engine_mix(payload: dict[str, object]) -> dict[str, object]:
    """The mission's mix, or a non-mutating projection of a legacy Mission.

    Missions planned before the mixer carry only `engine`; reading them must
    never rewrite them, so the legacy view reports the executor as automatic
    and the reviewer as the overseer's existing order. `planning` is None
    there because a legacy Mission genuinely does not record it — inventing
    the executor's name would read as evidence.
    """
    mix = payload.get("engine_mix")
    if isinstance(mix, dict) and set(mix) == set(_ENGINE_MIX_KEYS):
        return dict(mix)
    return {
        "planning": None, "execution": str(payload.get("engine") or "codex"),
        "execution_mode": AUTO, "execution_fallback_reason": None,
        "review": None, "review_mode": AUTO,
    }


def mission_routing_view(payload: dict[str, object]) -> dict[str, object]:
    """Non-mutating read projection of a Mission's routing outcome.

    New Missions (PR642 WP 5.9 onward) carry one authoritative
    ``routing_decision`` and this reads it directly. Historical M1 Missions
    (a bare ``routing`` risk/size snapshot, no M2 fields at all) and M2
    Missions (``model``/``execution_effort``/``mission_class``/
    ``routing_rationale`` recorded alongside ``routing``, but no
    ``routing_decision``) predate that writer and are read from their own
    original fields instead — never rewritten, never reinterpreted through
    the new schema. A mission-class policy of ``"inherit"`` reads the same
    way in both eras: the M2 risk/size recommendation, never the Oracle's
    own planning provider.

    This is the sunset-gated compatibility reader (tests/test_sunsets.py):
    it exists only to keep pre-WP-5.9 Missions displaying and validating the
    way they always did, and is retired at the Epoch-3 graph epoch cut once
    no such Mission remains to read.
    """
    routing = payload.get("routing") if isinstance(payload.get("routing"), dict) else {}
    selected = routing.get("selected") if isinstance(routing.get("selected"), dict) else {}
    decision = payload.get("routing_decision")
    if isinstance(decision, dict):
        return {
            "source": "routing_decision",
            "risk_tier": decision.get("risk_tier"), "size": decision.get("size"),
            "executor": decision.get("selected", {}).get("executor"),
            "model": decision.get("model"),
            "planning_effort": decision.get("selected", {}).get("planning_effort"),
            "reviewer_tier": decision.get("selected", {}).get("reviewer_tier"),
            "execution_effort": decision.get("selected", {}).get("execution_effort"),
            "mission_class": decision.get("mission_class"),
            "winning_rule": decision.get("winning_rule"),
        }
    rationale = (payload.get("routing_rationale")
                 if isinstance(payload.get("routing_rationale"), dict) else {})
    return {
        "source": "legacy",
        "risk_tier": routing.get("risk_tier"), "size": routing.get("size"),
        "executor": str(payload.get("engine") or selected.get("executor") or ""),
        "model": payload.get("model"),
        "planning_effort": selected.get("planning_effort"),
        "reviewer_tier": selected.get("reviewer_tier"),
        "execution_effort": payload.get("execution_effort"),
        "mission_class": payload.get("mission_class"),
        "winning_rule": rationale.get("winning_rule"),
    }


def render_engine_mix(mix: dict[str, object]) -> str:
    """The one plan/execute/review line every text surface renders.

    Push card, PR body, and exported evidence share this vocabulary and this
    field order so the phone and the desk never describe a mix differently.
    `*` marks an explicit selection, matching the routing line's override
    convention.
    """
    execution = str(mix.get("execution") or "?")
    review = str(mix.get("review") or "independent order")
    explicit = (mix.get("execution_mode") == "explicit",
                mix.get("review_mode") == "explicit")
    execution_mode = mix.get("execution_mode")
    execution_label = (f"{execution} (automatic fallback)"
                       if execution_mode == "auto_fallback" else
                       f"{execution}{'*' if explicit[0] else ''}")
    line = (f"plan {mix.get('planning') or 'unrecorded'}"
            f" · execute {execution_label}"
            f" · review {review}{'*' if explicit[1] else ''}")
    if mix.get("execution_fallback_reason"):
        line += f" — {mix['execution_fallback_reason']}"
    return line + (" (* explicit)" if any(explicit) else "")


def _destination_host(value: str) -> str:
    """Return the host portion without resolving DNS or accepting ambiguity."""
    destination = value.strip()
    if destination.startswith("["):
        close = destination.find("]")
        if close > 0 and (close == len(destination) - 1
                          or destination[close + 1:].startswith(":")):
            return destination[1:close]
    try:
        ipaddress.ip_address(destination)
        return destination
    except ValueError:
        pass
    host, separator, port = destination.rpartition(":")
    if separator and host and port.isdigit():
        return host
    return destination


def classify_network_destination(destination: str) -> dict[str, object]:
    """Classify one declared destination without DNS or other host I/O."""
    value = destination.strip()
    host = _destination_host(value)
    if host.lower() == "localhost":
        enforced = True
        rationale = NETWORK_LOOPBACK_ENFORCED_RATIONALE
    else:
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            enforced = False
            rationale = NETWORK_HOSTNAME_ADVISORY_RATIONALE
        else:
            enforced = True
            rationale = (NETWORK_LOOPBACK_ENFORCED_RATIONALE
                         if address.is_loopback
                         else NETWORK_LITERAL_ENFORCED_RATIONALE)
    return {
        "destination": value, "enforced": enforced, "rationale": rationale,
    }


def classified_network_destinations(
    destinations: list[str],
) -> list[dict[str, object]]:
    return [classify_network_destination(item) for item in destinations]


def default_authority_envelope(payload: dict[str, object]) -> dict[str, object]:
    """Derive the truthful v2 envelope for a legacy Mission payload."""
    writable_paths = list(payload.get("writable_paths") or [])
    network = bool(payload.get("network"))
    network_destinations = ({
        "granted": {"allowed": None},
        "enforced": False,
        "rationale": ("network approved without an explicit destination "
                      "allowlist; egress is unrestricted and not "
                      "kernel-scoped by destination"),
    } if network else {
        "granted": {"allowed": []},
        "enforced": True,
        "rationale": ("no external network requested; loopback remains "
                      "kernel-enforced for local verification servers"),
    })
    return {
        "writable_data": {
            "granted": writable_paths, "enforced": True,
            "rationale": ("writable_paths ceiling, checked by the overseer's "
                          "live envelope and scope.writable_path_enforcement"),
        },
        "readable_data": {
            "granted": "repository worktree, unscoped", "enforced": False,
            "rationale": "no readable-data allowlist mechanism exists",
        },
        "network_destinations": network_destinations,
        "package_channels": {
            "granted": "unscoped", "enforced": False,
            "rationale": "no package-channel allowlist mechanism exists",
        },
        "credentials_identity": {
            "granted": ("acting as the approved execution engine identity; "
                        "no per-credential scoping"),
            "enforced": False,
            "rationale": ("no credential-scoping or acting-identity "
                          "enforcement mechanism exists"),
        },
        "external_mutations": {
            "granted": "unscoped beyond verification commands' own side effects",
            "enforced": False,
            "rationale": "no external-mutation tracking mechanism exists",
        },
        "data_flows": {
            "granted": "unscoped", "enforced": False,
            "rationale": "no data-flow tracking mechanism exists",
        },
        "irreversible_consequences": {
            "granted": "none authorized beyond the mission's declared outcome",
            "enforced": False,
            "rationale": "no automated irreversibility check exists",
        },
    }


def authority_envelope_with_destinations(
    payload: dict[str, object], destinations: list[str],
) -> dict[str, object]:
    """Build a canonical envelope whose mixed allowlist remains truthful."""
    envelope = default_authority_envelope(payload)
    allowed = classified_network_destinations(destinations)
    fully_enforced = all(bool(item["enforced"]) for item in allowed)
    envelope["network_destinations"] = {
        "granted": {"allowed": allowed},
        "enforced": fully_enforced,
        "rationale": (
            "all declared destinations are kernel-enforced by sandbox-exec"
            if fully_enforced else NETWORK_HOSTNAME_ADVISORY_RATIONALE
        ),
    }
    return envelope


def mission_authority_envelope(payload: dict[str, object]) -> dict[str, object]:
    envelope = payload.get("authority_envelope")
    if (isinstance(envelope, dict)
            and set(envelope) == set(AUTHORITY_ENVELOPE_DIMENSIONS)):
        return copy.deepcopy(envelope)
    return default_authority_envelope(payload)


def _granted_network_destinations(
    payload: dict[str, object],
) -> list[dict[str, object]] | None:
    """The approval's declared destination entries; ``None`` is legacy."""
    if not isinstance(payload.get("authority_envelope"), dict):
        return None
    network = mission_authority_envelope(payload).get("network_destinations") or {}
    allowed = (network.get("granted") or {}).get("allowed")
    if allowed is None:
        return None
    return [item for item in allowed
            if isinstance(item, dict) and item.get("destination")]


def enforced_network_destinations(payload: dict[str, object]) -> list[str] | None:
    """Return only the subset the profile may grant; ``None`` is legacy."""
    granted = _granted_network_destinations(payload)
    if granted is None:
        return None
    return [str(item["destination"]) for item in granted
            if item.get("enforced") is True]


def declared_network_destinations(payload: dict[str, object]) -> list[str] | None:
    """Every destination the approval declared, enforced or advisory.

    The executor egress cell (``runner/egress.py``) admits destinations by
    name at a loopback proxy, so hostnames the kernel profile can only
    advise on are enforceable there. ``None`` is a legacy payload.
    """
    granted = _granted_network_destinations(payload)
    if granted is None:
        return None
    return [str(item["destination"]) for item in granted]


def _authority_envelope_problems(payload: dict[str, object]) -> list[str]:
    envelope = payload.get("authority_envelope")
    if envelope is None:
        return []
    if (not isinstance(envelope, dict)
            or set(envelope) != set(AUTHORITY_ENVELOPE_DIMENSIONS)):
        return ["invalid:authority_envelope"]
    problems: list[str] = []
    for key in AUTHORITY_ENVELOPE_DIMENSIONS:
        entry = envelope[key]
        if (not isinstance(entry, dict)
                or set(entry) != set(_AUTHORITY_ENVELOPE_ENTRY_KEYS)
                or type(entry.get("enforced")) is not bool
                or not isinstance(entry.get("rationale"), str)
                or not entry["rationale"].strip()):
            problems.append(f"invalid:authority_envelope.{key}")
    writable = envelope.get("writable_data")
    if (isinstance(writable, dict)
            and (writable.get("granted") != payload.get("writable_paths")
                 or writable.get("enforced") is not True)):
        problems.append("invalid:authority_envelope.writable_data.granted")
    network = envelope.get("network_destinations")
    if isinstance(network, dict):
        granted = network.get("granted")
        allowed = granted.get("allowed") if isinstance(granted, dict) else object()
        if not isinstance(granted, dict) or set(granted) != {"allowed"}:
            problems.append("invalid:authority_envelope.network_destinations.granted")
        elif allowed is None:
            if network.get("enforced") is not False:
                problems.append("invalid:authority_envelope.network_destinations.allowed")
        elif not isinstance(allowed, list):
            problems.append("invalid:authority_envelope.network_destinations.allowed")
        else:
            valid = True
            for item in allowed:
                if (not isinstance(item, dict)
                        or set(item) != set(_NETWORK_DESTINATION_KEYS)
                        or not isinstance(item.get("destination"), str)
                        or not item["destination"].strip()
                        or item != classify_network_destination(item["destination"])):
                    valid = False
                    break
            if not valid or network.get("enforced") is not all(
                    bool(item.get("enforced")) for item in allowed
                    if isinstance(item, dict)):
                problems.append("invalid:authority_envelope.network_destinations.allowed")
            elif allowed and payload.get("network") is not True:
                problems.append(
                    "invalid:authority_envelope.network_destinations.network")
    return problems


def _source_text(value: object) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _obligation(
    *, source_text: str, source_class: str, scope: str,
    enforcement_class: str, required_evidence_shape: str,
    structured_reference: str,
    override_rationale: str | None = None,
) -> dict[str, object]:
    identity = {
        "source_class": source_class,
        "structured_reference": structured_reference,
    }
    return {
        "id": f"obligation:{content_digest(identity)}",
        "source_text": source_text,
        "source_digest": content_digest(source_text),
        "source_class": source_class,
        "scope": scope,
        "enforcement_class": enforcement_class,
        "required_evidence_shape": required_evidence_shape,
        "status": OBLIGATION_STATUS,
        "structured_reference": structured_reference,
        "override_rationale": override_rationale,
    }


def _repository_constraint_records(
    payload: dict[str, object],
) -> tuple[list[dict[str, object]], list[str]]:
    """Read only constraint records already carried by the Mission.

    ``canonical_verification`` is the repository observation Agent OS already
    records.  ``repository.constraints`` and the top-level
    ``repository_constraints`` are accepted structured extension points for
    owner-authored Missions; neither is populated by inspecting repository
    prose here.
    """
    repository = payload.get("repository")
    if not isinstance(repository, dict):
        return [], []
    records: list[dict[str, object]] = []
    problems: list[str] = []
    if "canonical_verification" in repository:
        verification = repository.get("canonical_verification")
        records.append({
            "reference": "repository.canonical_verification",
            "text": _source_text(verification),
            "enforcement_class": (
                "verification" if isinstance(verification, dict)
                and isinstance(verification.get("argv"), list)
                and bool(verification["argv"]) else "owner_observed"),
            "required_evidence_shape": (
                "command_result" if isinstance(verification, dict)
                and isinstance(verification.get("argv"), list)
                and bool(verification["argv"])
                else "owner_or_device_observation"),
            "override_rationale": None,
        })

    collections = []
    if "constraints" in repository:
        collections.append(("repository.constraints", repository["constraints"]))
    if "repository_constraints" in payload:
        collections.append((
            "repository_constraints", payload["repository_constraints"]))
    for prefix, raw_constraints in collections:
        if not isinstance(raw_constraints, list):
            problems.append(f"invalid:{prefix}")
            continue
        for index, raw in enumerate(raw_constraints):
            reference = f"{prefix}.{index}"
            if isinstance(raw, str) and raw.strip():
                records.append({
                    "reference": reference, "text": raw,
                    "enforcement_class": "mechanical",
                    "required_evidence_shape": "repository_constraint_observation",
                    "override_rationale": None,
                })
                continue
            if not isinstance(raw, dict):
                problems.append(f"invalid:{reference}")
                continue
            text = raw.get("text")
            enforcement = raw.get("enforcement_class", "mechanical")
            evidence = raw.get("required_evidence_shape")
            rationale = raw.get("override_rationale")
            if evidence is None:
                evidence = (
                    "owner_or_device_observation"
                    if enforcement == "owner_observed"
                    else "command_result" if enforcement == "verification"
                    else "binding_review_verdict" if enforcement == "review"
                    else "repository_constraint_observation")
            if (not isinstance(text, str) or not text.strip()
                    or enforcement not in OBLIGATION_ENFORCEMENT_CLASSES
                    or evidence not in OBLIGATION_EVIDENCE_SHAPES
                    or (rationale is not None and (
                        not isinstance(rationale, str) or not rationale.strip()))):
                problems.append(f"invalid:{reference}")
                continue
            if rationale is not None and enforcement != "owner_observed":
                problems.append("invalid:obligation_contract.incompatible_override")
            records.append({
                "reference": reference, "text": text,
                "enforcement_class": enforcement,
                "required_evidence_shape": evidence,
                "override_rationale": rationale,
            })

    declarations = payload.get("repository_constraint_overrides")
    overrides: list[tuple[str, object]] = []
    if declarations is not None:
        if isinstance(declarations, dict):
            overrides = list(declarations.items())
        elif isinstance(declarations, list):
            for index, declaration in enumerate(declarations):
                if (not isinstance(declaration, dict)
                        or set(declaration) != {"constraint", "rationale"}
                        or not isinstance(declaration.get("constraint"), str)):
                    problems.append(
                        f"invalid:repository_constraint_overrides.{index}")
                    continue
                overrides.append((
                    str(declaration["constraint"]), declaration["rationale"]))
        else:
            problems.append("invalid:repository_constraint_overrides")
    seen_overrides: dict[str, str] = {}
    for target, raw_rationale in overrides:
        if (not isinstance(raw_rationale, str)
                or not raw_rationale.strip()):
            problems.append("invalid:repository_constraint_overrides")
            continue
        matches = [record for record in records if target in (
            record["reference"], record["text"])]
        if not matches:
            problems.append("invalid:obligation_contract.override_reference")
            continue
        if target in seen_overrides and seen_overrides[target] != raw_rationale:
            problems.append("invalid:obligation_contract.contradictory_override")
            continue
        seen_overrides[target] = raw_rationale
        for record in matches:
            existing = record.get("override_rationale")
            if existing is not None and existing != raw_rationale:
                problems.append(
                    "invalid:obligation_contract.contradictory_override")
                continue
            record["override_rationale"] = raw_rationale
            record["enforcement_class"] = "owner_observed"
            record["required_evidence_shape"] = "owner_or_device_observation"
    declarations_by_text: dict[str, tuple[object, object, object]] = {}
    for record in records:
        declaration = (
            record.get("enforcement_class"),
            record.get("required_evidence_shape"),
            record.get("override_rationale"))
        prior = declarations_by_text.get(str(record["text"]))
        if prior is not None and prior != declaration:
            problems.append("invalid:obligation_contract.duplicate_conflict")
        declarations_by_text[str(record["text"])] = declaration
    return records, problems


def _expected_obligations(
    payload: dict[str, object],
) -> tuple[list[dict[str, object]], list[str]]:
    obligations: list[dict[str, object]] = []
    coverage = payload.get("criteria_coverage")
    covered = {
        criterion for entry in coverage or [] if isinstance(entry, list)
        for criterion in entry if isinstance(criterion, str)
    } if isinstance(coverage, list) else set()
    for index, criterion in enumerate(payload.get("success_criteria") or []):
        if not isinstance(criterion, str):
            continue
        from .proof_stages import criterion_enforcement
        enforcement, evidence_shape = criterion_enforcement(payload, criterion, criterion in covered)
        obligations.append(_obligation(
            source_text=criterion, source_class="criterion", scope="outcome",
            enforcement_class=enforcement,
            required_evidence_shape=evidence_shape,
            structured_reference=f"success_criteria.{index}",
        ))
    for field, source_class, scope in (
        ("included_scope", "included_scope", "included"),
        ("excluded_scope", "excluded_scope", "excluded"),
    ):
        for index, item in enumerate(payload.get(field) or []):
            if isinstance(item, str):
                obligations.append(_obligation(
                    source_text=item, source_class=source_class, scope=scope,
                    enforcement_class="mechanical",
                    required_evidence_shape="scope_observation",
                    structured_reference=f"{field}.{index}",
                ))
    envelope = payload.get("authority_envelope")
    if isinstance(envelope, dict):
        for dimension in AUTHORITY_ENVELOPE_DIMENSIONS:
            if dimension not in envelope:
                continue
            entry = envelope[dimension]
            enforced = isinstance(entry, dict) and entry.get("enforced") is True
            obligations.append(_obligation(
                source_text=_source_text(entry),
                source_class="authority_dimension", scope="authority",
                enforcement_class="mechanical" if enforced else "owner_observed",
                required_evidence_shape=(
                    "scope_observation" if enforced
                    else "owner_or_device_observation"),
                structured_reference=f"authority_envelope.{dimension}",
            ))
    constraint_records, problems = _repository_constraint_records(payload)
    for record in constraint_records:
        obligations.append(_obligation(
            source_text=str(record["text"]),
            source_class="repository_constraint", scope="repository",
            enforcement_class=str(record["enforcement_class"]),
            required_evidence_shape=str(record["required_evidence_shape"]),
            structured_reference=str(record["reference"]),
            override_rationale=(str(record["override_rationale"])
                                if record["override_rationale"] is not None
                                else None),
        ))
    commands = payload.get("verification_commands")
    if isinstance(commands, list):
        for index, command in enumerate(commands):
            mapped = (
                coverage[index] if isinstance(coverage, list)
                and index < len(coverage) and isinstance(coverage[index], list)
                else [])
            obligations.append(_obligation(
                source_text=_source_text({
                    "command": command, "criteria": mapped}),
                source_class="verification_mapping", scope="verification",
                enforcement_class="verification",
                required_evidence_shape="command_result",
                structured_reference=f"criteria_coverage.{index}",
            ))
    obligations.sort(key=lambda item: (
        _OBLIGATION_SOURCE_ORDER[str(item["source_class"])],
        str(item["structured_reference"]), str(item["id"])))
    return obligations, problems


def compile_mission_obligations(payload: dict[str, object]) -> dict[str, object]:
    """Compile once, before the Mission digest; never repair an existing list."""
    if "obligation_contract" in payload:
        contract = payload["obligation_contract"]
        return contract if isinstance(contract, dict) else {}
    if "authority_envelope" not in payload:
        payload["authority_envelope"] = default_authority_envelope(payload)
    obligations, _ = _expected_obligations(payload)
    bound = {"version": OBLIGATION_CONTRACT_VERSION,
             "obligations": obligations}
    contract = {**bound, "digest": content_digest(bound)}
    payload["obligation_contract"] = contract
    return contract


def obligation_contract_problems(payload: dict[str, object]) -> list[str]:
    """Pure validation of the already-digested executable obligation list."""
    contract = payload.get("obligation_contract")
    if contract is None:
        return ["missing:obligation_contract"]
    if (not isinstance(contract, dict)
            or set(contract) != {"version", "obligations", "digest"}
            or contract.get("version") != OBLIGATION_CONTRACT_VERSION
            or not isinstance(contract.get("obligations"), list)
            or not isinstance(contract.get("digest"), str)):
        return ["invalid:obligation_contract"]
    problems: list[str] = []
    obligations = contract["obligations"]
    seen: dict[tuple[object, object], dict[str, object]] = {}
    for item in obligations:
        if not isinstance(item, dict) or set(item) != set(_OBLIGATION_KEYS):
            problems.append("invalid:obligation_contract.required_fields")
            continue
        reference = item.get("structured_reference")
        key = (item.get("source_class"), reference)
        if key in seen:
            problems.append("invalid:obligation_contract.duplicate_conflict")
        else:
            seen[key] = item
        if (not isinstance(item.get("id"), str)
                or not isinstance(item.get("source_text"), str)
                or not isinstance(item.get("source_digest"), str)
                or item.get("source_class") not in OBLIGATION_SOURCE_CLASSES
                or item.get("scope") not in OBLIGATION_SCOPES
                or item.get("enforcement_class")
                not in OBLIGATION_ENFORCEMENT_CLASSES
                or item.get("required_evidence_shape")
                not in OBLIGATION_EVIDENCE_SHAPES
                or item.get("status") != OBLIGATION_STATUS
                or not isinstance(reference, str) or not reference):
            problems.append("invalid:obligation_contract.field_value")
            continue
        if content_digest(item["source_text"]) != item["source_digest"]:
            problems.append("invalid:obligation_contract.source_digest")
        compatible_evidence = {
            "mechanical": {"scope_observation",
                           "repository_constraint_observation"},
            "verification": {"command_result", "host_command_result", "live_probe_result"},
            "review": {"binding_review_verdict"},
            "owner_observed": {"owner_or_device_observation"},
        }
        if item["required_evidence_shape"] not in compatible_evidence[
                str(item["enforcement_class"])]:
            problems.append(
                "invalid:obligation_contract.incompatible_enforcement")
        expected_id = _obligation(
            source_text=item["source_text"], source_class=item["source_class"],
            scope=item["scope"], enforcement_class=item["enforcement_class"],
            required_evidence_shape=item["required_evidence_shape"],
            structured_reference=reference,
            override_rationale=item.get("override_rationale"),
        )["id"]
        if item["id"] != expected_id:
            problems.append("invalid:obligation_contract.structured_reference")
        rationale = item.get("override_rationale")
        if rationale is not None and (
                not isinstance(rationale, str) or not rationale.strip()
                or item.get("source_class") != "repository_constraint"
                or item.get("enforcement_class") != "owner_observed"
                or item.get("required_evidence_shape")
                != "owner_or_device_observation"):
            problems.append("invalid:obligation_contract.incompatible_override")
    bound = {"version": contract["version"], "obligations": obligations}
    if content_digest(bound) != contract["digest"]:
        problems.append("invalid:obligation_contract.digest")
    expected, expected_problems = _expected_obligations(payload)
    problems.extend(expected_problems)
    if obligations != expected:
        actual_refs = {
            item.get("structured_reference") for item in obligations
            if isinstance(item, dict)}
        expected_refs = {item["structured_reference"] for item in expected}
        if actual_refs != expected_refs:
            problems.append("invalid:obligation_contract.structured_reference")
        if len(obligations) != len(expected):
            problems.append("invalid:obligation_contract.completeness")
        if actual_refs == expected_refs and obligations != expected:
            problems.append("invalid:obligation_contract.contract_mismatch")
    return list(dict.fromkeys(problems))


def obligation_preapproval_findings(
    payload: dict[str, object],
) -> list[dict[str, object]]:
    """Exact owner-visible advisories; these never claim evidence exists."""
    coverage = payload.get("criteria_coverage")
    covered = {
        item for entry in coverage or [] if isinstance(entry, list)
        for item in entry if isinstance(item, str)
    } if isinstance(coverage, list) else set()
    findings = [{
        "name": "obligation.uncovered_criterion", "severity": "advisory",
        "criterion": criterion, "text": criterion,
    } for criterion in payload.get("success_criteria") or []
        if isinstance(criterion, str) and criterion not in covered]
    records, _ = _repository_constraint_records(payload)
    findings.extend({
        "name": "obligation.repository_constraint_override",
        "severity": "advisory", "constraint": record["text"],
        "rationale": record["override_rationale"], "text": record["text"],
    } for record in records if record.get("override_rationale") is not None)
    return findings


def live_retirement_problems(value: object) -> list[str]:
    """Exact immutable probe targets; repository authority belongs to the Mission."""
    if not isinstance(value, list):
        return ["invalid:retires_live_probes"]
    keys = {"mission_id", "criterion", "probe_digest", "reason"}
    seen = set()
    for entry in value:
        if (not isinstance(entry, dict) or set(entry) != keys
                or any(not isinstance(entry[key], str) or not entry[key].strip()
                       for key in keys)
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", entry["probe_digest"])):
            return ["invalid:retires_live_probes"]
        target = (entry["mission_id"], entry["criterion"], entry["probe_digest"])
        if target in seen:
            return ["duplicate:retires_live_probes"]
        seen.add(target)
    return []


HELDOUT_ACCEPTANCE_FAILURE_POLICY = "advisory"


def heldout_acceptance_problems(value: object) -> list[str]:
    """Validate private bundle references without retrieving or executing them.

    Each declaration has id, bundle_digest and commands (a nonempty list of
    argv lists). Only failure_policy is optional, and its sole value is
    advisory, also the fixed semantics when omitted. Unknown keys, including
    embedded bundle/test bodies and blocking-policy switches, are refused.
    An empty declaration list is allowed; validation never inserts defaults.
    """
    problem = "invalid:heldout_acceptance"
    if not isinstance(value, list):
        return [problem]
    required = {"id", "bundle_digest", "commands"}
    seen: set[str] = set()
    for entry in value:
        if (not isinstance(entry, dict) or not required <= set(entry)
                or set(entry) - required - {"failure_policy"}
                or entry.get("failure_policy", HELDOUT_ACCEPTANCE_FAILURE_POLICY)
                != HELDOUT_ACCEPTANCE_FAILURE_POLICY):
            return [problem]
        identifier, digest = entry["id"], entry["bundle_digest"]
        if (not isinstance(identifier, str) or not identifier.strip()
                or identifier != identifier.strip() or "\0" in identifier
                or not isinstance(digest, str)
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)):
            return [problem]
        commands = entry["commands"]
        if (not isinstance(commands, list) or not commands
                or any(not isinstance(argv, list) or not argv
                       or any(not isinstance(arg, str) or not arg.strip()
                              or "\0" in arg for arg in argv)
                       for argv in commands)):
            return [problem]
        if identifier in seen:
            return ["duplicate:heldout_acceptance"]
        seen.add(identifier)
    return []


def _delivery_integration_problems(delivery: object) -> list[str]:
    if not isinstance(delivery, dict) or "integrate_upstream" not in delivery:
        return []
    if type(delivery["integrate_upstream"]) is not bool:
        return ["invalid:delivery.integrate_upstream"]
    from .spec_gate import delivery_request_findings
    if delivery_request_findings(delivery):
        return ["invalid:delivery.integrate_upstream.unsupported"]
    return []


def validate_mission_payload(payload: dict[str, object]) -> list[str]:
    """The one deliberate validation surface: approval binds this payload, so
    it must be complete. Everything else in the system stays loose."""
    # This call is the final composition boundary used by Planner: all
    # structured fields are settled, while neither the Mission node nor its
    # digest exists yet. Compile only an absent contract. A supplied contract
    # is treated as immutable input and validated below without repair.
    composable = (
        isinstance(payload.get("repository"), dict)
        and isinstance(payload.get("writable_paths"), list)
        and all(isinstance(payload.get(field), list) for field in (
            "included_scope", "excluded_scope", "success_criteria",
            "verification_commands")))
    if composable and "obligation_contract" not in payload:
        compile_mission_obligations(payload)
    problems = [f"missing:{key}" for key in _REQUIRED_FIELDS if key not in payload]
    if payload.get('protected_acceptance') is not None:
        from .protected_acceptance import validate_reference
        try:validate_reference(payload['protected_acceptance'])
        except (ValueError,TypeError):problems.append('invalid:protected_acceptance')
    delivery = payload.get("delivery")
    if isinstance(delivery, dict) and delivery.get("endpoint", "pull_request") not in ("pull_request", "merged", "live"):
        problems.append("invalid:delivery.endpoint")
    problems.extend(_delivery_integration_problems(delivery))
    # The requested execution host is owner authority carried verbatim from
    # an authenticated spec: present means a non-empty host name, absent
    # means automatic placement. Null is not a supported payload value.
    if "execution_host" in payload:
        host = payload.get("execution_host")
        if not isinstance(host, str) or not host.strip():
            problems.append("invalid:execution_host")
    if "retires_live_probes" in payload:
        problems.extend(live_retirement_problems(payload["retires_live_probes"]))
    if "heldout_acceptance" in payload:
        problems.extend(heldout_acceptance_problems(payload["heldout_acceptance"]))
    repository = payload.get("repository")
    if isinstance(repository, dict):
        problems.extend(
            f"missing:repository.{key}" for key in _REQUIRED_REPOSITORY
            if key not in repository
        )
    limits = payload.get("limits")
    if isinstance(limits, dict):
        problems.extend(
            f"missing:limits.{key}" for key in _REQUIRED_LIMITS if key not in limits
        )
    for field in ("included_scope", "excluded_scope", "success_criteria"):
        values = payload.get(field)
        if not isinstance(values, list) or any(
            not isinstance(value, str) or not value.strip() for value in values
        ):
            problems.append(f"invalid:{field}")
    if Scout.is_scout(payload):
        problems.extend(Scout.containment_problems(payload))
    elif (not isinstance(payload.get("writable_paths"), list)
          or not payload.get("writable_paths")):
        problems.append("invalid:writable_paths")
    role = payload.get("execution_role")
    if role is not None:
        keys = ("id", "phase", "version", "label", "description", "instructions", "digest")
        if not isinstance(role, dict) or any(not isinstance(role.get(key), str) or
                                             not role.get(key) for key in keys):
            problems.append("invalid:execution_role")
        elif role.get("phase") != "execution":
            problems.append("invalid:execution_role.phase")
        else:
            bound = {key: role[key] for key in keys if key != "digest"}
            if content_digest(bound) != role.get("digest"):
                problems.append("invalid:execution_role.digest")
    best_of_n = payload.get("best_of_n")
    if best_of_n is not None and not isinstance(best_of_n, bool):
        problems.append("invalid:best_of_n")
    if "structure_growth_budget" in payload:
        problems.extend(structure_growth_budget_problems(
            payload.get("structure_growth_budget")))
    commands = payload.get("verification_commands")
    if not isinstance(commands, list) or any(
        not isinstance(argv, list) or not argv for argv in commands or [None]
    ):
        problems.append("invalid:verification_commands")
    coverage = payload.get("criteria_coverage")
    if coverage is not None:
        criteria = payload.get("success_criteria")
        criteria_values = criteria if isinstance(criteria, list) else []
        if (
            not isinstance(coverage, list)
            or not isinstance(commands, list)
            or len(coverage) != len(commands)
            or any(
                not isinstance(entry, list)
                or any(
                    not isinstance(item, str) or item not in criteria_values
                    for item in entry
                )
                for entry in coverage
            )
        ):
            problems.append("invalid:criteria_coverage")
    routing_decision = payload.get("routing_decision")
    decision_valid = False
    if routing_decision is not None:
        try:
            validate_routing_decision(routing_decision)
        except RoutingDecisionError:
            problems.append("invalid:routing_decision")
        else:
            decision_valid = True
            for key, expected in (
                ("engine", routing_decision["selected"]["executor"]),
                ("model", routing_decision["model"]),
                ("execution_effort", routing_decision["selected"]["execution_effort"]),
                ("mission_class", routing_decision["mission_class"]),
            ):
                if key in payload and payload[key] != expected:
                    problems.append(f"invalid:routing_decision.{key}_mismatch")
            try:
                expected_recommended = recommendation(
                    routing_decision["risk_tier"], routing_decision["size"])
            except (KeyError, TypeError, ValueError):
                problems.append("invalid:routing_decision.recommendation")
            else:
                live_recommended = {
                    field: routing_decision["recommended"].get(field)
                    for field in ("executor", "planning_effort", "reviewer_tier")
                }
                if live_recommended != expected_recommended:
                    problems.append("invalid:routing_decision.recommendation")
    routing = payload.get("routing")
    route_keys = ("executor", "planning_effort", "reviewer_tier")
    if not isinstance(routing, dict):
        problems.append("invalid:routing")
    else:
        recommended = routing.get("recommended")
        selected = routing.get("selected")
        overrides = routing.get("overrides")
        if routing.get("risk_tier") not in ("low", "high"):
            problems.append("invalid:routing.risk_tier")
        if routing.get("size") not in ("docs-only", "small-code", "large-code"):
            problems.append("invalid:routing.size")
        if any(not isinstance(value, dict) or set(value) != set(route_keys)
               for value in (recommended, selected, overrides)):
            problems.append("invalid:routing.snapshot")
        elif (any(not isinstance(overrides[key], bool) for key in route_keys) or
              payload.get("engine") != selected.get("executor")):
            problems.append("invalid:routing.selection")
        else:
            if (selected.get("planning_effort") not in ("low", "medium", "high") or
                    selected.get("reviewer_tier") not in
                    ("light", "standard", "strict") or
                    not isinstance(selected.get("executor"), str) or
                    not selected.get("executor")):
                problems.append("invalid:routing.selection")
            try:
                expected = recommendation(routing["risk_tier"], routing["size"])
                expected_risk = evidence_risk_tier(
                    payload.get("repository") or {},
                    list(payload.get("writable_paths") or []),
                )
            except (KeyError, TypeError, ValueError):
                problems.append("invalid:routing.snapshot")
            else:
                if recommended != expected or routing["risk_tier"] != expected_risk:
                    problems.append("invalid:routing.recommendation")
                execution_fallback = (
                    isinstance(payload.get("engine_mix"), dict)
                    and payload["engine_mix"].get("execution_mode") == "auto_fallback")
                # The authoritative routing_decision (validated above) is the
                # only permitted justification for a non-owner executor
                # divergence that is not a declared engine_mix fallback: its
                # own reason must be a genuine policy/ledger rule, not
                # "unchanged" or "owner-directive", and it must name the same
                # selected executor this payload records. There is no
                # separate ad hoc exception any more — an unoverridden
                # divergence with no validated routing_decision backing it
                # is rejected.
                decision_policy_selection = (
                    decision_valid
                    and routing_decision["reasons"].get("executor") in (
                        "qualified-ledger", "mission-class-policy",
                        "exploration", "proportional-allocation")
                    and routing_decision["selected"].get("executor") ==
                    selected.get("executor"))
                if any(not overrides[key] and selected[key] != recommended[key]
                       and not (key == "executor" and
                                (execution_fallback or decision_policy_selection))
                       for key in route_keys):
                    problems.append("invalid:routing.default")
    # Model and execution effort distinguish M2 Missions from M1 Missions,
    # which already recorded class, classifier version, and rationale. Once
    # either new field appears, the complete M2 group is required.
    m2_keys = ("model", "execution_effort", "mission_class",
               "mission_class_version", "routing_rationale")
    m2_present = "model" in payload or "execution_effort" in payload
    if m2_present and not all(key in payload for key in m2_keys):
        problems.append("invalid:routing.m2_incomplete")
    elif m2_present:
        model = payload.get("model")
        if model is not None and (not isinstance(model, str) or not model):
            problems.append("invalid:model")
        from .routing_ledger import valid_unsupported_effort_default
        if (payload.get("execution_effort") not in ("low", "medium", "high")
                and not (decision_valid and valid_unsupported_effort_default(payload))):
            problems.append("invalid:execution_effort")
        from .routing_ledger import MISSION_CLASSES, CLASSIFIER_VERSION
        if (payload.get("mission_class") not in MISSION_CLASSES or
                payload.get("mission_class_version") != CLASSIFIER_VERSION):
            problems.append("invalid:mission_class")
        rationale = payload.get("routing_rationale")
        if (not isinstance(rationale, dict) or
                rationale.get("engine") != payload.get("engine") or
                rationale.get("model") != model or
                rationale.get("execution_effort") != payload.get("execution_effort") or
                rationale.get("winning_rule") not in (
                    "owner-directive", "qualified-ledger", "mission-class-policy",
                    "deterministic-fallback", "exploration",
                    "proportional-allocation")):
            problems.append("invalid:routing_rationale")
    problems.extend(_engine_mix_problems(payload))
    problems.extend(_authority_envelope_problems(payload))
    if "obligation_contract" in payload:
        problems.extend(obligation_contract_problems(payload))
    return problems


def engine_mix_request(
    *, planning: str, execution: str | None = None, review: str | None = None,
) -> dict[str, str]:
    """Normalize a caller's phase selections into the authoritative request.

    Blank, missing, and the literal "auto" all mean the same thing: let the
    existing policy decide that phase. Legacy callers who send only a
    planning engine land here unchanged, with both other phases automatic.
    """
    normalize = lambda value: (  # noqa: E731
        str(value).strip() if value is not None and str(value).strip() else AUTO)
    return {
        "planning": str(planning).strip(),
        "execution": normalize(execution),
        "review": normalize(review),
    }


def check_engine_mix_request(
    request: dict[str, str], *, oracle_engines, execution_engines,
    reviewer_engines=None, planning_ineligible_engines=None,
) -> None:
    """Reject an unusable mix BEFORE an Oracle turn can be spent.

    Availability is checked against what this host actually configured, so a
    selection that could never run is a correction at the form, not a
    mission that fails minutes later. Whether an explicit reviewer collides
    with an AUTOMATIC executor cannot be known until routing resolves the
    proposal; `validate_mission_payload` catches that case.

    ``planning_ineligible_engines`` is the caller's combined declared+learned
    set (engine_health's capability table already folds both together);
    omitting it falls back to the declared-only ``PLANNING_INELIGIBLE_ENGINES``
    so this guard never silently disappears for a caller that forgets to pass
    the learned half.
    """
    planning = request["planning"]
    if planning not in oracle_engines:
        raise MissionError("engine_mix.unknown_planning_engine", planning)
    ineligible_planning = (
        set(PLANNING_INELIGIBLE_ENGINES) if planning_ineligible_engines is None
        else set(planning_ineligible_engines))
    if planning in ineligible_planning:
        raise MissionError("engine_mix.planning_ineligible", planning)
    execution = request["execution"]
    if execution != AUTO and execution not in execution_engines:
        raise MissionError("engine_mix.unknown_execution_engine", execution)
    review = request["review"]
    if review == AUTO:
        return
    if review in REVIEW_INELIGIBLE_ENGINES:
        raise MissionError("engine_mix.review_ineligible", review)
    eligible = (set(reviewer_engines) if reviewer_engines is not None else
                set(oracle_engines) - set(REVIEW_INELIGIBLE_ENGINES))
    if review not in eligible:
        raise MissionError("engine_mix.unknown_review_engine", review)
    if review == execution:
        raise MissionError("engine_mix.review_matches_execution", review)
    if execution == AUTO and not (set(execution_engines) - {review}):
        raise MissionError(
            "engine_mix.review_matches_execution",
            f"automatic execution has no configured adapter independent from {review}",
        )


def mission_digest(payload: dict[str, object]) -> str:
    """One content digest over the complete canonical Mission. This is the
    entire authority model: change anything consequential and approval
    invalidates itself."""
    return content_digest(payload)


def check_approval(
    payload: dict[str, object], *, approved_digest: str, approved_base_commit: str,
) -> None:
    if mission_digest(payload) != approved_digest:
        raise MissionError("approval.digest_mismatch")
    repository = payload.get("repository") or {}
    if repository.get("base_commit") != approved_base_commit:
        raise MissionError("approval.base_commit_mismatch")
