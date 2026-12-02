"""Provider-neutral continuity snapshots for the children of one Program.

A Program fans one approved parent goal out to several children. Each child
runs in its own process, often on a different provider, and may be resumed
after a host restart. None of that may depend on a prior transcript: a
transcript is provider-owned, unverified, and unavailable after a switch.

This module is the replacement. Given the verified Program contract and its
obligation records, it builds one canonical, digest-bound snapshot per
*eligible* child — a child whose durable state says ``ready`` or
``resumed`` — from durable facts alone, and records it as Evidence.

What one snapshot carries
-------------------------
The approved parent goal, the child's active obligations, satisfied
preconditions, relevant prior decisions, accepted assumptions,
evidence-backed rejected approaches, the current candidate and base
identities, unresolved risks, and exactly one next authorized action —
plus the parent authority ceiling, copied unchanged.

What one snapshot refuses to carry
----------------------------------
- Superseded facts: a corrected fact must never travel beside its successor.
- Stale facts: the declared invalidation surface moved in git since the
  fact was last validated.
- Irrelevant facts: scoped to a different child.
- Untrusted or uncorroborated Memory: the memory firewall's own decision
  governs admission, and an uncorroborated Memory statement may never
  become an obligation, an accepted assumption, a decision, a risk verdict,
  or an authorized action.
- Private reasoning: provider session identifiers, transcript text, hidden
  reasoning, and chain-of-thought. Emission is whitelist-only, and a fact
  that carries such a field is rejected rather than quietly trimmed.
- Widened authority: a next action asking for writable paths, network,
  credentials, or external mutations beyond the parent ceiling is rejected.

Everything unavailable is stated. A required section with no admissible
fact appears in ``missing_facts``; a relevant fact dropped by the context
budget appears in ``evicted_facts`` with its cost. Silence is never used to
mean "nothing was known".

Reuse, not reinvention: the token budget, deterministic eviction, and
staleness primitives come from ``orientation_map``; the graph node and edge
record shape and the canonical digest come from ``brain_continuity``; the
Memory admission decision comes from ``memory_firewall``. This module adds
no node type, no edge type, and no Memory kind.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from . import memory_firewall
from .brain_continuity import canonical_digest, edge_record, node_record
from .execution_contract import canonical_json
from .orientation_map import (
    changed_paths_since,
    estimate_path_tokens,
    estimate_text_tokens,
    pack_within_budget,
    surface_is_stale,
    validate_budget,
)

SCHEMA_VERSION = 1

#: Evidence payload kind. Not a new node type, not a new Memory kind.
SNAPSHOT_KIND = "program.continuity_snapshot"

#: Only these durable child states get a snapshot.
ELIGIBLE_CHILD_STATES = frozenset({"ready", "resumed"})

#: Sections filled from durable facts, in report order.
FACT_SECTIONS = (
    "active_obligations",
    "satisfied_preconditions",
    "relevant_decisions",
    "accepted_assumptions",
    "rejected_approaches",
    "unresolved_risks",
)

#: The single-valued section carrying the one next authorized action.
NEXT_ACTION_SECTION = "next_authorized_action"

SELECTABLE_SECTIONS = (*FACT_SECTIONS, NEXT_ACTION_SECTION)

#: Sections that carry authority. An uncorroborated Memory statement may
#: never reach one of these (mission invariant), even when the memory
#: firewall admitted the Memory itself.
AUTHORITY_BEARING_SECTIONS = frozenset({
    "active_obligations",
    "relevant_decisions",
    "accepted_assumptions",
    "unresolved_risks",
    NEXT_ACTION_SECTION,
})

#: Every section a snapshot must either fill or explicitly declare missing.
REQUIRED_SECTIONS = (
    "parent_goal",
    *FACT_SECTIONS,
    "candidate_identity",
    "base_identity",
    NEXT_ACTION_SECTION,
)

#: Fact kinds that are private reasoning by definition.
PRIVATE_FACT_KINDS = frozenset({
    "chain_of_thought", "hidden_reasoning", "private_reasoning",
    "provider_session", "reasoning", "thinking", "transcript",
    "transcript_excerpt",
})

#: Fields that carry provider-local or private content. A fact mapping that
#: contains one is rejected: the upstream contract must not route reasoning
#: or session state through a durable snapshot at all.
PRIVATE_FACT_FIELDS = frozenset({
    "chain_of_thought", "hidden_reasoning", "prompt", "prompt_body",
    "provider_session", "provider_session_id", "raw_log", "raw_logs",
    "reasoning", "session", "session_id", "thinking", "thought",
    "transcript", "transcript_text", "turn_text",
})

#: Graph node types whose existence can corroborate a Memory statement.
#: Memory corroborating Memory is not corroboration.
CORROBORATING_NODE_TYPES = frozenset({
    "Answer", "Decision", "Evidence", "PullRequest", "Receipt", "Review",
    "Run",
})

#: Upstream claim-trust verdict that already proves corroboration.
CORROBORATED_TRUST = "corroborated"

#: Token cost charged for one fact's structural envelope.
FACT_OVERHEAD_TOKENS = 3

#: Default context budget, in the same deterministic token unit the
#: Orientation Map uses.
DEFAULT_CONTEXT_BUDGET = 2000

# Exclusion reasons, in check order.
REASON_PRIVATE = "private_reasoning"
REASON_IRRELEVANT = "irrelevant"
REASON_SUPERSEDED = "superseded"
REASON_STALE = "stale"
REASON_MEMORY_UNSCREENED = "memory_unscreened"
REASON_UNCORROBORATED = "uncorroborated_memory"
REASON_UNSUPPORTED_REJECTION = "unsupported_rejection"
REASON_AUTHORITY_WIDENED = "authority_widened"
REASON_SURPLUS_ACTION = "surplus_next_action"
REASON_BUDGET = "context_budget"

# Missing-fact reasons.
MISSING_NO_FACT = "no_durable_fact"
MISSING_EVICTED = "evicted_by_context_budget"
MISSING_UNAPPROVED_GOAL = "goal_not_approved"


class ProgramContinuityError(ValueError):
    """The supplied Program contract cannot produce a truthful snapshot."""


# ---------------------------------------------------------------------------
# Paths and authority
# ---------------------------------------------------------------------------

def normalize_paths(values: object) -> tuple[str, ...]:
    """Deduplicated, slash-normalized, order-preserving repo-relative paths."""
    if isinstance(values, (str, bytes)):
        values = (values,)
    if not isinstance(values, Iterable):
        raise ProgramContinuityError("program_continuity.paths_invalid")
    cleaned = []
    for value in values:
        text = str(value or "").strip().replace("\\", "/")
        while text.startswith("./"):
            text = text[2:]
        text = text.rstrip("/")
        if text:
            cleaned.append(text)
    return tuple(dict.fromkeys(cleaned))


def path_within(candidate: str, ceiling: str) -> bool:
    """Whether ``candidate`` lies at or under ``ceiling``.

    Deliberately one-directional, unlike brain_trust's floor-module match:
    an authority ceiling is only satisfied by containment *inside* the
    granted path. A child asking for the parent directory of a granted file
    is widening, not matching.
    """
    return candidate == ceiling or candidate.startswith(ceiling + "/")


@dataclass(frozen=True)
class Authority:
    """One authority ceiling: writable paths plus three binary powers."""

    writable_paths: tuple[str, ...] = ()
    network: bool = False
    credentials: tuple[str, ...] = ()
    external_mutations: tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, raw: object) -> "Authority":
        if raw is None:
            return cls()
        if isinstance(raw, Authority):
            return raw
        if not isinstance(raw, Mapping):
            raise ProgramContinuityError("program_continuity.authority_invalid")
        return cls(
            writable_paths=normalize_paths(raw.get("writable_paths") or ()),
            network=bool(raw.get("network")),
            credentials=tuple(sorted({
                str(item).strip() for item in (raw.get("credentials") or ())
                if str(item).strip()})),
            external_mutations=tuple(sorted({
                str(item).strip()
                for item in (raw.get("external_mutations") or ())
                if str(item).strip()})),
        )

    def to_dict(self) -> dict:
        return {
            "writable_paths": list(self.writable_paths),
            "network": self.network,
            "credentials": list(self.credentials),
            "external_mutations": list(self.external_mutations),
        }

    def widening_against(self, ceiling: "Authority") -> tuple[str, ...]:
        """Every way this authority exceeds ``ceiling``, sorted."""
        breaches = []
        for path in self.writable_paths:
            if not any(path_within(path, granted)
                       for granted in ceiling.writable_paths):
                breaches.append(f"writable_paths:{path}")
        if self.network and not ceiling.network:
            breaches.append("network")
        for name in self.credentials:
            if name not in ceiling.credentials:
                breaches.append(f"credentials:{name}")
        for name in self.external_mutations:
            if name not in ceiling.external_mutations:
                breaches.append(f"external_mutations:{name}")
        return tuple(sorted(breaches))


# ---------------------------------------------------------------------------
# Durable facts
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class EvidenceRef:
    """One graph reference offered as support for a fact."""

    node_type: str
    node_id: str

    def to_dict(self) -> dict:
        return {"node_type": self.node_type, "node_id": self.node_id}


@dataclass(frozen=True)
class ContinuityFact:
    """One durable, provider-neutral fact considered for a snapshot."""

    section: str
    fact_id: str
    statement: str
    kind: str = ""
    child_ids: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()
    evidence: tuple[EvidenceRef, ...] = ()
    confidence: float = 1.0
    source_node_type: str = ""
    source_node_id: str = ""
    superseded: bool = False
    validated_commit: str = ""
    invalidation_surface: tuple[str, ...] = ()
    claim_trust: str = ""
    authority: Authority | None = None
    private_fields: tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, raw: object) -> "ContinuityFact":
        if isinstance(raw, ContinuityFact):
            return raw
        if not isinstance(raw, Mapping):
            raise ProgramContinuityError("program_continuity.fact_invalid")
        section = str(raw.get("section") or "").strip()
        if section not in SELECTABLE_SECTIONS:
            raise ProgramContinuityError(
                f"program_continuity.fact_section_invalid:{section}")
        fact_id = str(raw.get("fact_id") or raw.get("id") or "").strip()
        if not fact_id:
            raise ProgramContinuityError("program_continuity.fact_id_missing")
        statement = " ".join(str(raw.get("statement") or "").split())
        if not statement:
            raise ProgramContinuityError(
                f"program_continuity.fact_statement_missing:{fact_id}")
        confidence = raw.get("confidence", 1.0)
        if (not isinstance(confidence, (int, float))
                or isinstance(confidence, bool)
                or not 0.0 <= float(confidence) <= 1.0):
            raise ProgramContinuityError(
                f"program_continuity.fact_confidence_invalid:{fact_id}")
        source = raw.get("source") or {}
        if not isinstance(source, Mapping):
            raise ProgramContinuityError(
                f"program_continuity.fact_source_invalid:{fact_id}")
        kind = str(raw.get("kind") or "").strip()
        private = set(PRIVATE_FACT_FIELDS) & {str(key) for key in raw.keys()}
        if kind in PRIVATE_FACT_KINDS:
            private.add("kind")
        authority = raw.get("authority")
        return cls(
            section=section,
            fact_id=fact_id,
            statement=statement,
            kind=kind,
            child_ids=tuple(sorted({
                str(item).strip() for item in (raw.get("child_ids") or ())
                if str(item).strip()})),
            paths=normalize_paths(raw.get("paths") or ()),
            evidence=_evidence_refs(raw.get("evidence") or ()),
            confidence=float(confidence),
            source_node_type=str(source.get("node_type") or "").strip(),
            source_node_id=str(source.get("node_id") or "").strip(),
            superseded=bool(raw.get("superseded")),
            validated_commit=str(raw.get("validated_commit") or "").strip(),
            invalidation_surface=normalize_paths(
                raw.get("invalidation_surface") or ()),
            claim_trust=str(raw.get("claim_trust") or "").strip(),
            authority=(Authority.from_mapping(authority)
                       if authority is not None else None),
            private_fields=tuple(sorted(private)),
        )

    @property
    def from_memory(self) -> bool:
        return self.source_node_type == "Memory" and bool(self.source_node_id)

    def applies_to(self, child_id: str) -> bool:
        """Program-wide facts apply to every child; scoped facts to theirs."""
        return not self.child_ids or child_id in self.child_ids

    def token_cost(self) -> int:
        return (estimate_text_tokens(self.statement)
                + estimate_path_tokens(self.paths)
                + FACT_OVERHEAD_TOKENS)

    def to_dict(self) -> dict:
        """Whitelist-only emission: no field can leak by being unrecognized."""
        record = {
            "fact_id": self.fact_id,
            "section": self.section,
            "statement": self.statement,
            "kind": self.kind,
            "paths": list(self.paths),
            "evidence": [ref.to_dict() for ref in self.evidence],
            "confidence": self.confidence,
            "source": {"node_type": self.source_node_type,
                       "node_id": self.source_node_id},
            "token_cost": self.token_cost(),
        }
        if self.authority is not None:
            record["authority"] = self.authority.to_dict()
        return record


def _evidence_refs(raw: object) -> tuple[EvidenceRef, ...]:
    if isinstance(raw, Mapping):
        raw = (raw,)
    refs = []
    for item in raw or ():
        if isinstance(item, EvidenceRef):
            refs.append(item)
            continue
        if not isinstance(item, Mapping):
            raise ProgramContinuityError("program_continuity.evidence_invalid")
        node_type = str(item.get("node_type") or "").strip()
        node_id = str(item.get("node_id") or "").strip()
        if not node_type or not node_id:
            raise ProgramContinuityError("program_continuity.evidence_invalid")
        refs.append(EvidenceRef(node_type, node_id))
    return tuple(sorted(refs, key=lambda ref: (ref.node_type, ref.node_id)))


def _fact_sort_key(fact: ContinuityFact):
    """Order-independent value key: best first, cheapest first on ties."""
    return (
        -float(fact.confidence),
        fact.token_cost(),
        SELECTABLE_SECTIONS.index(fact.section),
        fact.fact_id,
        fact.statement,
    )


# ---------------------------------------------------------------------------
# Program contract
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Identity:
    """A candidate or base identity: branch, commit, and content digest."""

    branch: str = ""
    commit: str = ""
    digest: str = ""

    @classmethod
    def from_mapping(cls, raw: object) -> "Identity":
        if raw is None:
            return cls()
        if isinstance(raw, Identity):
            return raw
        if not isinstance(raw, Mapping):
            raise ProgramContinuityError("program_continuity.identity_invalid")
        return cls(
            branch=str(raw.get("branch") or "").strip(),
            commit=str(raw.get("commit") or "").strip(),
            digest=str(raw.get("digest") or "").strip(),
        )

    @property
    def present(self) -> bool:
        return bool(self.branch or self.commit or self.digest)

    def to_dict(self) -> dict:
        return {"branch": self.branch, "commit": self.commit,
                "digest": self.digest}

    def token_cost(self) -> int:
        return estimate_text_tokens(
            " ".join(part for part in (self.branch, self.commit, self.digest)
                     if part))


@dataclass(frozen=True)
class ParentGoal:
    """The approved parent goal. Only an approved goal may be carried."""

    statement: str = ""
    approved: bool = False
    approval_id: str = ""
    approved_by: str = ""

    @classmethod
    def from_mapping(cls, raw: object) -> "ParentGoal":
        if raw is None:
            return cls()
        if isinstance(raw, ParentGoal):
            return raw
        if isinstance(raw, str):
            raw = {"statement": raw}
        if not isinstance(raw, Mapping):
            raise ProgramContinuityError("program_continuity.goal_invalid")
        approval_id = str(raw.get("approval_id") or "").strip()
        return cls(
            statement=" ".join(str(raw.get("statement") or "").split()),
            approved=bool(raw.get("approved", bool(approval_id))),
            approval_id=approval_id,
            approved_by=str(raw.get("approved_by") or "").strip(),
        )

    def to_dict(self) -> dict:
        return {"statement": self.statement, "approval_id": self.approval_id,
                "approved_by": self.approved_by}

    def token_cost(self) -> int:
        return estimate_text_tokens(self.statement) + FACT_OVERHEAD_TOKENS


@dataclass(frozen=True)
class ProgramChild:
    """One Program child and its durable execution identity."""

    child_id: str
    durable_state: str
    candidate: Identity = Identity()
    base: Identity = Identity()

    @classmethod
    def from_mapping(cls, raw: object) -> "ProgramChild":
        if isinstance(raw, ProgramChild):
            return raw
        if not isinstance(raw, Mapping):
            raise ProgramContinuityError("program_continuity.child_invalid")
        child_id = str(raw.get("child_id") or raw.get("id") or "").strip()
        if not child_id:
            raise ProgramContinuityError("program_continuity.child_id_missing")
        return cls(
            child_id=child_id,
            durable_state=str(raw.get("durable_state")
                              or raw.get("state") or "").strip(),
            candidate=Identity.from_mapping(raw.get("candidate")),
            base=Identity.from_mapping(raw.get("base")),
        )

    @property
    def eligible(self) -> bool:
        return self.durable_state in ELIGIBLE_CHILD_STATES


@dataclass(frozen=True)
class ContinuityInput:
    """Runtime-only durable inputs used to build continuity snapshots."""

    program_id: str
    repo_root: str
    goal: ParentGoal
    authority: Authority
    children: tuple[ProgramChild, ...] = ()
    facts: tuple[ContinuityFact, ...] = ()
    context_budget: int = DEFAULT_CONTEXT_BUDGET

    @classmethod
    def from_mapping(cls, raw: object) -> "ContinuityInput":
        if isinstance(raw, ContinuityInput):
            return raw
        if not isinstance(raw, Mapping):
            raise ProgramContinuityError("program_continuity.contract_invalid")
        program_id = str(raw.get("program_id") or "").strip()
        if not program_id:
            raise ProgramContinuityError(
                "program_continuity.program_id_missing")
        budget = raw.get("context_budget", DEFAULT_CONTEXT_BUDGET)
        validate_budget(budget)
        children = tuple(ProgramChild.from_mapping(child)
                         for child in (raw.get("children") or ()))
        seen = [child.child_id for child in children]
        if len(set(seen)) != len(seen):
            raise ProgramContinuityError(
                "program_continuity.duplicate_child_id")
        facts = tuple(ContinuityFact.from_mapping(fact)
                      for fact in (raw.get("facts") or ()))
        fact_ids = [fact.fact_id for fact in facts]
        if len(set(fact_ids)) != len(fact_ids):
            raise ProgramContinuityError("program_continuity.duplicate_fact_id")
        return cls(
            program_id=program_id,
            repo_root=str(
                Path(str(raw.get("repo_root") or ".")).expanduser()),
            goal=ParentGoal.from_mapping(raw.get("goal")
                                         or raw.get("parent_goal")),
            authority=Authority.from_mapping(raw.get("authority")),
            children=children,
            facts=facts,
            context_budget=int(budget),
        )


def eligible_children(contract: ContinuityInput) -> tuple[ProgramChild, ...]:
    """Children whose durable state marks them ready or resumed, in id order."""
    return tuple(sorted(
        (child for child in contract.children if child.eligible),
        key=lambda child: child.child_id))


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------

class _StalenessProbe:
    """Cached git staleness lookups for one build.

    One ``git diff`` per distinct validated commit, reused across children,
    so a Program with many children does not re-run the same probe.
    """

    def __init__(self, repo_root: str, changed_paths=None) -> None:
        self._repo_root = repo_root
        self._override = None if changed_paths is None else set(changed_paths)
        self._cache: dict[str, set[str]] = {}

    def is_stale(self, fact: ContinuityFact) -> bool:
        surface = set(fact.invalidation_surface) | set(fact.paths)
        if not surface:
            return False
        if self._override is not None:
            return surface_is_stale(surface, self._override)
        if not fact.validated_commit:
            return False
        changed = self._cache.get(fact.validated_commit)
        if changed is None:
            changed = changed_paths_since(
                self._repo_root, fact.validated_commit)
            self._cache[fact.validated_commit] = changed
        return surface_is_stale(surface, changed)


def _memory_decision(
    fact: ContinuityFact, *, graph, repo_root: str, memory_decisions,
) -> dict | None:
    """The memory firewall's own decision for a Memory-sourced fact.

    Precomputed decisions (``screen_memories`` output) win; otherwise the
    firewall is consulted directly. This module never re-implements the
    scope, supersession, or creator-trust rules.
    """
    if memory_decisions:
        decision = memory_decisions.get(fact.source_node_id)
        if isinstance(decision, Mapping):
            return dict(decision)
    if graph is None:
        return None
    node = graph.get(fact.source_node_id)
    if node is None or node.type != "Memory":
        return None
    return memory_firewall.screen_memory(node, graph, repo_root=repo_root)


def _corroborated(fact: ContinuityFact, *, graph) -> bool:
    """Whether a Memory statement carries independent, non-Memory support."""
    if fact.claim_trust == CORROBORATED_TRUST:
        return True
    for ref in fact.evidence:
        if ref.node_type not in CORROBORATING_NODE_TYPES:
            continue
        if graph is None:
            return True
        node = graph.get(ref.node_id)
        if node is not None and node.type == ref.node_type:
            return True
    return False


def _exclusion_reason(
    fact: ContinuityFact, child: ProgramChild, *, ceiling: Authority,
    staleness: _StalenessProbe, graph, repo_root: str, memory_decisions,
) -> str | None:
    """The first reason this fact may not enter this child's snapshot."""
    if fact.private_fields:
        return REASON_PRIVATE
    if not fact.applies_to(child.child_id):
        return REASON_IRRELEVANT
    if fact.superseded:
        return REASON_SUPERSEDED
    if staleness.is_stale(fact):
        return REASON_STALE
    if fact.from_memory:
        decision = _memory_decision(
            fact, graph=graph, repo_root=repo_root,
            memory_decisions=memory_decisions)
        if decision is None:
            return REASON_MEMORY_UNSCREENED
        if not decision.get("included"):
            return f"memory_{decision.get('reason') or 'excluded'}"
        if (fact.section in AUTHORITY_BEARING_SECTIONS
                and not _corroborated(fact, graph=graph)):
            return REASON_UNCORROBORATED
    if fact.section == "rejected_approaches" and not fact.evidence:
        return REASON_UNSUPPORTED_REJECTION
    if fact.section == NEXT_ACTION_SECTION:
        widening = (fact.authority or Authority()).widening_against(ceiling)
        if widening:
            return f"{REASON_AUTHORITY_WIDENED}:{','.join(widening)}"
    return None


def _excluded_record(fact: ContinuityFact, reason: str) -> dict:
    """Ids and a reason only — an excluded fact's content never travels."""
    return {"fact_id": fact.fact_id, "section": fact.section, "reason": reason}


# ---------------------------------------------------------------------------
# Snapshot construction
# ---------------------------------------------------------------------------

def build_child_snapshot(
    contract: ContinuityInput, child: ProgramChild, *, graph=None,
    memory_decisions: Mapping[str, Mapping] | None = None,
    changed_paths: Iterable[str] | None = None,
    staleness: _StalenessProbe | None = None,
) -> dict:
    """One canonical, digest-bound continuity snapshot for one child."""
    if not child.eligible:
        raise ProgramContinuityError(
            f"program_continuity.child_ineligible:{child.child_id}")
    probe = staleness or _StalenessProbe(contract.repo_root, changed_paths)
    ceiling = contract.authority

    admitted: list[ContinuityFact] = []
    excluded: list[dict] = []
    for fact in contract.facts:
        reason = _exclusion_reason(
            fact, child, ceiling=ceiling, staleness=probe, graph=graph,
            repo_root=contract.repo_root, memory_decisions=memory_decisions)
        if reason is None:
            admitted.append(fact)
        else:
            excluded.append(_excluded_record(fact, reason))

    # Exactly one next authorized action. Surplus admitted actions are
    # reported, never silently dropped.
    actions = sorted(
        (fact for fact in admitted if fact.section == NEXT_ACTION_SECTION),
        key=_fact_sort_key)
    next_action = actions[0] if actions else None
    for surplus in actions[1:]:
        excluded.append(_excluded_record(surplus, REASON_SURPLUS_ACTION))

    goal = contract.goal if contract.goal.approved else None
    floor = sum((
        goal.token_cost() if goal is not None else 0,
        child.candidate.token_cost(),
        child.base.token_cost(),
        next_action.token_cost() if next_action is not None else 0,
    ))
    if floor > contract.context_budget:
        raise ProgramContinuityError(
            "program_continuity.budget_below_authority_floor:"
            f"{child.child_id}:{floor}>{contract.context_budget}")

    selectable = [fact for fact in admitted
                  if fact.section != NEXT_ACTION_SECTION]
    kept, evicted = pack_within_budget(
        selectable, contract.context_budget - floor,
        cost=lambda fact: fact.token_cost(), key=_fact_sort_key)

    sections = {section: [] for section in FACT_SECTIONS}
    for fact in kept:
        sections[fact.section].append(fact.to_dict())
    for records in sections.values():
        records.sort(key=lambda record: (record["fact_id"],
                                         record["statement"]))

    evicted_records = [
        {**_excluded_record(fact, REASON_BUDGET),
         "token_cost": fact.token_cost()}
        for fact in sorted(evicted, key=_fact_sort_key)
    ]
    evicted_sections = {record["section"] for record in evicted_records}

    missing = []
    if goal is None:
        missing.append({
            "section": "parent_goal",
            "reason": (MISSING_UNAPPROVED_GOAL if contract.goal.statement
                       else MISSING_NO_FACT),
        })
    for section in FACT_SECTIONS:
        if sections[section]:
            continue
        missing.append({
            "section": section,
            "reason": (MISSING_EVICTED if section in evicted_sections
                       else MISSING_NO_FACT),
        })
    if not child.candidate.present:
        missing.append({"section": "candidate_identity",
                        "reason": MISSING_NO_FACT})
    if not child.base.present:
        missing.append({"section": "base_identity",
                        "reason": MISSING_NO_FACT})
    if next_action is None:
        # The action is part of the authority floor, never budget-evicted:
        # absence here always means no admissible action existed.
        missing.append({"section": NEXT_ACTION_SECTION,
                        "reason": MISSING_NO_FACT})

    used = floor + sum(fact.token_cost() for fact in kept)
    content = {
        "schema_version": SCHEMA_VERSION,
        "kind": SNAPSHOT_KIND,
        "program_id": contract.program_id,
        "repo_root": contract.repo_root,
        "child_id": child.child_id,
        "child_state": child.durable_state,
        "parent_goal": goal.to_dict() if goal is not None else None,
        "authority": ceiling.to_dict(),
        "candidate_identity": (child.candidate.to_dict()
                               if child.candidate.present else None),
        "base_identity": child.base.to_dict() if child.base.present else None,
        "sections": sections,
        NEXT_ACTION_SECTION: (next_action.to_dict()
                              if next_action is not None else None),
        "context_budget": {"limit": contract.context_budget,
                           "floor": floor, "used": used},
        "missing_facts": sorted(
            missing, key=lambda item: (item["section"], item["reason"])),
        "excluded_facts": sorted(
            excluded,
            key=lambda item: (item["section"], item["fact_id"],
                              item["reason"])),
        "evicted_facts": evicted_records,
    }
    return {**content, "snapshot_digest": canonical_digest(content)}


def build_program_snapshots(
    contract: ContinuityInput | Mapping, *, graph=None,
    memory_decisions: Mapping[str, Mapping] | None = None,
    changed_paths: Iterable[str] | None = None,
) -> list[dict]:
    """One snapshot per eligible child, ordered by child id.

    An ineligible child produces nothing at all: no snapshot, no placeholder.
    """
    parsed = ContinuityInput.from_mapping(contract)
    probe = _StalenessProbe(parsed.repo_root, changed_paths)
    return [
        build_child_snapshot(
            parsed, child, graph=graph, memory_decisions=memory_decisions,
            staleness=probe)
        for child in eligible_children(parsed)
    ]


def snapshot_json(snapshot: Mapping) -> str:
    """The one canonical JSON encoding of a snapshot, digest included."""
    return canonical_json(snapshot)


def snapshot_digest(snapshot: Mapping) -> str:
    """Recompute a snapshot's digest from its own canonical content."""
    content = {key: value for key, value in snapshot.items()
               if key != "snapshot_digest"}
    return canonical_digest(content)


def verify_snapshot_digest(snapshot: Mapping) -> bool:
    """Whether a recorded snapshot still matches its bound digest."""
    return snapshot.get("snapshot_digest") == snapshot_digest(snapshot)


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------

def record_program_snapshots(
    graph, contract: ContinuityInput | Mapping, *, actor: str = "agentos",
    program_node_id: str | None = None,
    memory_decisions: Mapping[str, Mapping] | None = None,
    changed_paths: Iterable[str] | None = None,
) -> list[dict]:
    """Record one Evidence snapshot per eligible child and return the records.

    Existing contracts only: an ``Evidence`` node carrying the canonical
    snapshot, and a ``derived_from`` edge to the Program node when one was
    supplied. No new node type, edge type, or Memory kind.
    """
    parsed = ContinuityInput.from_mapping(contract)
    if program_node_id and graph.get(str(program_node_id)) is None:
        raise ProgramContinuityError(
            f"program_continuity.program_node_missing:{program_node_id}")
    snapshots = build_program_snapshots(
        parsed, graph=graph, memory_decisions=memory_decisions,
        changed_paths=changed_paths)
    records = []
    for snapshot in snapshots:
        node = graph.put_node("Evidence", {
            "kind": SNAPSHOT_KIND,
            "program_id": parsed.program_id,
            "child_id": snapshot["child_id"],
            "snapshot_digest": snapshot["snapshot_digest"],
            "snapshot": snapshot,
        }, {"creator": actor, "program_id": parsed.program_id})
        edges = []
        if program_node_id:
            edges.append(graph.put_edge(
                node.id, str(program_node_id), "derived_from"))
        records.append({
            "child_id": snapshot["child_id"],
            "snapshot": snapshot,
            "snapshot_digest": snapshot["snapshot_digest"],
            "node": node_record(node),
            "edges": [edge_record(edge) for edge in edges],
        })
    return records


__all__ = [
    "AUTHORITY_BEARING_SECTIONS", "Authority", "CORROBORATING_NODE_TYPES",
    "ContinuityFact", "DEFAULT_CONTEXT_BUDGET", "ELIGIBLE_CHILD_STATES",
    "EvidenceRef", "FACT_SECTIONS", "Identity", "NEXT_ACTION_SECTION",
    "PRIVATE_FACT_FIELDS", "PRIVATE_FACT_KINDS", "ParentGoal",
    "ContinuityInput", "ProgramChild", "ProgramContinuityError",
    "REQUIRED_SECTIONS", "SCHEMA_VERSION", "SNAPSHOT_KIND",
    "build_child_snapshot", "build_program_snapshots", "eligible_children",
    "normalize_paths", "path_within", "record_program_snapshots",
    "snapshot_digest", "snapshot_json", "verify_snapshot_digest",
]
