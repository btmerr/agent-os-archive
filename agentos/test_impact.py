"""Bounded changed-symbol closure for guarded Python verification.

Authored verification commands remain the mission's primary proof.  This
module closes the narrower failure class where a changed or removed Python
callable is still named by a registered test module that the author omitted.
Every observation is derived from the committed base/head trees; comments do
not count as references, and modules are deduplicated. When more registered
modules reference changed symbols than the closure inspects, verification
runs the composition gate's own selection, shards and platform placement
for the candidate instead, and records that fallback in its evidence; when
that selection cannot be computed, verification refuses and names the cause.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
from pathlib import Path, PurePosixPath
import posixpath
import re
import sys
from typing import Any, Iterable, Mapping, Sequence

from . import verification_preflight
from .manifest import generate_manifest
from .architecture_contract import (
    MODULE_MAP_PATH, MODULE_MAP_REGENERATION, ArchitectureContractError, load_architecture_module_map,
)
from .git_inspection import (
    READ_ONLY_CONFIG, READ_ONLY_ENV, GitInspectionError, capture, decode_text,
    require_revision,
)
from .repository_index import (
    RepositoryIndexError,
    build_repository_index,
    callable_fingerprints as _callables,
    call_target_scopes as _call_target_scopes,
    referenced_symbols as _referenced_symbols,
)
from .runner.verify import verification_seal


GATE_REGISTRY = "tools/test_gate.py"
GATE_MANIFEST = "tests/gate_manifest.json"
MAX_CHANGED_SYMBOLS = 256
MAX_REFERENCE_CANDIDATES = 256
MAX_ADDED_MODULES = 12
PROOF_IMPORT_HUB_LIMIT = 8
MAX_IMPORT_SELECTED_PROOFS = 6
MAX_DIRECT_IMPORTERS = 16
MAX_OVERFLOW_IMPORTERS = 32
# VerificationRunner.run's default before missions passed their own budget.
LEGACY_RECEIPT_TIMEOUT_SECONDS = 600.0
_STAGE = "test_impact"
_MISSING_REFERENCE = re.compile(
    r"^(?:AttributeError: .*(?:has no attribute|does not have the attribute)"
    r"|ImportError: cannot import name|ModuleNotFoundError: No module named)"
    r" ['\"]([^'\"]+)['\"]",
)
_BLOB_MODES = frozenset({"100644", "100755"})


class TestImpactError(RuntimeError):
    """A complete bounded impact plan could not be established."""

    def __init__(self, code: str, detail: str, remedy: str,
                 evidence: Mapping[str, object] | None = None) -> None:
        self.code = code
        self.detail = " ".join(str(detail).split())[:500]
        self.remedy = remedy
        self.evidence = dict(evidence or {})
        super().__init__(f"{code}: {self.detail}")

    def to_event(self) -> dict[str, object]:
        return {"code": self.code, "detail": self.detail, "remedy": self.remedy,
                **self.evidence}

    def blocking_reason(self) -> str:
        return f"changed-symbol test-impact closure failed: {self.detail} — {self.remedy}"[:400]


class ReferenceFanoutError(TestImpactError):
    """More registered modules bind to changed symbols than the closure inspects."""

    def __init__(self, selected: Mapping[str, tuple[str, ...]],
                 definitions: Mapping[str, set[tuple[str, str]]]) -> None:
        self.reference_candidates = len(selected)
        self.cap = MAX_REFERENCE_CANDIDATES
        self.widest_symbols = _widest_symbols(selected, definitions)
        super().__init__(
            "test_impact.reference_fanout",
            _reference_fanout_detail(selected, definitions),
            "split the mission into smaller callable seams and retry",
        )

    def fanout(self) -> dict[str, object]:
        return {"reference_candidates": self.reference_candidates, "cap": self.cap,
                "detail": self.detail, "widest_symbols": self.widest_symbols}


@dataclass(frozen=True)
class ImpactedTest:
    module: str
    path: str
    symbols: tuple[str, ...]
    reasons: tuple[str, ...]

    @property
    def command(self) -> tuple[str, ...]:
        return ("python3", "-B", "-m", "unittest", f"tests.{self.module}")

    def to_dict(self) -> dict[str, object]:
        return {
            "module": self.module,
            "path": self.path,
            "symbols": list(self.symbols),
            "reasons": list(self.reasons),
        }


#: Deferred-tail reasons. A module never enters the bounded run set because
#: it is not a member of the proven-hermetic hermetic_modules allowlist (see
#: tests/gate_manifest.json) or the shared containment-hazard inventory
#: (verification_preflight.hazardous_test_modules) vetoes it despite
#: allowlisting, or because it is an allowlisted, clean module dropped
#: purely by the additions cap.
DEFERRED_NON_HERMETIC = "non_hermetic"
DEFERRED_OVER_CAP = "over_cap"


@dataclass(frozen=True)
class DeferredModule:
    module: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        return {"module": self.module, "reason": self.reason}


#: A whole module the composition gate leaves out of every shard: its
#: browser proof runs on a qualified browser host in deploy context.
DEFERRED_BROWSER_PROOF = "browser_proof"
DEFERRED_CONTAINED_VERIFICATION = "contained_verification"
#: Verification refuses with this code when reference fanout exceeds the cap
#: and the composition gate's selection or placement cannot be computed.
REFERENCE_FANOUT_FALLBACK_UNAVAILABLE = "test_impact.reference_fanout_fallback_unavailable"
#: The composition gate's pool worker for checks that are not whole modules.
#: -P keeps tools/ off sys.path; without it tools/operator.py shadows the
#: standard library's operator module and every pool proof dies at import
#: (Build 01M85CJ30S, 2026-11-24).
GATE_POOL_WORKER = ("python3", "-B", "-P", "tools/release_gate.py", "--worker")


@dataclass(frozen=True)
class GateShard:
    """One composition-gate group: a placed shard, or a pool group (shard None)."""
    shard: int | None
    platform: str
    checks: tuple[str, ...]
    command: tuple[str, ...]

    @property
    def label(self) -> str:
        return f"{self.platform}:{self.shard}" if self.shard is not None else f"pool:{self.checks[0]}"

    def runs_on(self, host: str) -> bool:
        """A macOS-placed shard never runs on another platform."""
        return self.platform != "macos" or host == "macos"

    def to_dict(self) -> dict[str, object]:
        return {"label": self.label, "shard": self.shard, "platform": self.platform,
                "checks": list(self.checks), "command": list(self.command)}


@dataclass(frozen=True)
class DeferredCheck:
    """A selected proof left to the deploy gate on a configured Mac."""
    check: str
    reason: str
    detail: str
    destination: str = "deploy_gate:configured_mac"

    def to_dict(self) -> dict[str, str]:
        return {"check": self.check, "reason": self.reason, "detail": self.detail,
                "destination": self.destination}


@dataclass(frozen=True)
class DeclaredCover:
    """A selected module an authored command runs whole, left out of its Linux shard."""
    check: str
    shard: str
    command_index: int
    command: tuple[str, ...]

    @property
    def label(self) -> str:
        return f"declared:{self.check}"

    def to_dict(self) -> dict[str, object]:
        return {"label": self.label, "check": self.check, "checks": [self.check],
                "shard": self.shard, "command_index": self.command_index,
                "command": list(self.command)}


@dataclass(frozen=True)
class GateFallback:
    """Composition-gate checks run when reference fanout exceeds the cap."""
    base_commit: str
    head_commit: str
    manifest_digest: str | None
    fanout: dict
    selection_reason: str
    selected_checks: tuple[str, ...]
    shards: tuple[GateShard, ...]
    deferred: tuple[DeferredCheck, ...] = ()
    declared_cover: tuple[DeclaredCover, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": "test-impact.gate-fallback.v1",
            "candidate": {"base_commit": self.base_commit, "head_commit": self.head_commit,
                          "manifest_digest": self.manifest_digest},
            **self.fanout,
            "selection": {"source": "select_change_checks", "reason": self.selection_reason,
                          "checks": list(self.selected_checks)},
            "shards": [item.to_dict() for item in self.shards],
            "deferred": [item.to_dict() for item in self.deferred],
            "declared_cover": [item.to_dict() for item in self.declared_cover],
        }


@dataclass(frozen=True)
class TestImpactPlan:
    source_paths: tuple[str, ...]
    changed_symbols: tuple[str, ...]
    selected: tuple[ImpactedTest, ...]
    covered: tuple[ImpactedTest, ...]
    additions: tuple[ImpactedTest, ...]
    deferred_modules: tuple[DeferredModule, ...]
    declared_commands: tuple[tuple[str, ...], ...]
    architecture_map_version: int | None = None
    architecture_map_digest: str | None = None
    gate_fallback: GateFallback | None = None

    @property
    def commands(self) -> tuple[tuple[str, ...], ...]:
        return self.commands_on(None)

    def commands_on(self, host: str | None) -> tuple[tuple[str, ...], ...]:
        """Authored, added and fallback commands; ``host`` drops shards it cannot run."""
        shards = self.gate_fallback.shards if self.gate_fallback else ()
        return (self.declared_commands + tuple(item.command for item in self.additions)
                + tuple(item.command for item in shards if host is None or item.runs_on(host)))

    def to_event(self) -> dict[str, object]:
        fallback = {} if self.gate_fallback is None else {
            "gate_fallback": self.gate_fallback.to_dict()}
        return {
            "schema": "changed-symbol-test-impact.v1",
            "source_paths": list(self.source_paths),
            "changed_symbols": list(self.changed_symbols),
            "selected": [item.to_dict() for item in self.selected],
            "covered_modules": [item.module for item in self.covered],
            "added_modules": [item.module for item in self.additions],
            "added_commands": [list(item.command) for item in self.additions],
            "deferred_to_deploy_gate": [
                item.to_dict() for item in self.deferred_modules],
            "architecture_map": {
                "version": self.architecture_map_version,
                "digest": self.architecture_map_digest,
            },
            **fallback,
        }


@dataclass(frozen=True)
class VerificationExecution:
    observations: list[dict]
    ok: bool
    blocked: str
    failure_evidence: str
    event_kind: str
    event: dict


@dataclass(frozen=True)
class VerificationRules:
    """What verification's own rules select for one change, by check."""
    source_paths: tuple[str, ...]
    changed_symbols: tuple[str, ...]
    selected: Mapping[str, ImpactedTest]
    gate_modules: frozenset[str]
    architecture_map: dict | None
    fanout: ReferenceFanoutError | None = None
    symbol_cap_exceeded: bool = False


def verification_rules(root: Path, base: str, head: str, manifest_entries: Sequence[dict],
                       registry, *, strict: bool = True) -> VerificationRules:
    """Changed-callable references, architecture focus, file consumers, cited
    tests and repository gates, each limited to registered modules.

    ``strict`` raises the changed-symbol cap, as verification always has. The
    shared selection passes False and skips the reference closure instead, so
    a release spanning many commits is never refused for its width.
    """
    try:
        architecture_map = load_architecture_module_map(root)
    except ArchitectureContractError:
        architecture_map = None
    source_paths, reasons, definitions = _changed_definitions(
        root, base, head, manifest_entries)
    symbols = tuple(sorted(reasons))
    capped = len(symbols) > MAX_CHANGED_SYMBOLS
    if capped and strict:
        raise TestImpactError(
            "test_impact.symbol_fanout",
            f"candidate changes {len(symbols)} callable symbols; cap is "
            f"{MAX_CHANGED_SYMBOLS}",
            "split the mission into smaller callable seams and retry",
        )
    index = build_repository_index(root, head, reference_names=() if capped else symbols)
    selected_by_module: dict[str, ImpactedTest] = {}
    fanout = None
    if not capped:
        # A deleted or renamed file is bound in the base tree, where it still exists.
        base_index = (build_repository_index(root, base, reference_names=symbols)
                      if _sources_absent(index, source_paths) else None)
        try:
            candidates = _index_reference_candidates(
                index, reasons, source_paths, registry, definitions, base_index=base_index)
        except ReferenceFanoutError as exc:
            fanout, candidates = exc, {}
        for module, references in candidates.items():
            selected_by_module[module] = ImpactedTest(
                module=module, path=f"tests/{module}.py", symbols=tuple(references),
                reasons=tuple(sorted({reason for symbol in references
                                      for reason in reasons[symbol]})))
    if architecture_map is not None:
        changed_paths = set(source_paths)
        for entry in architecture_map["modules"]:
            focused = declared_focus(architecture_map, entry["path"])
            if (entry["path"] not in changed_paths
                    or not isinstance(focused, list)):
                continue
            for module in focused:
                if module not in registry:
                    continue
                mapped = ImpactedTest(
                    module=module, path=f"tests/{module}.py",
                    symbols=symbols,
                    reasons=(f"{entry['path']}:architecture_map_focus",),
                )
                prior = selected_by_module.get(module)
                if prior is None:
                    selected_by_module[module] = mapped
                else:
                    selected_by_module[module] = ImpactedTest(
                        module=module, path=prior.path,
                        symbols=tuple(sorted(set(prior.symbols)
                                             | set(mapped.symbols))),
                        reasons=tuple(sorted(set(prior.reasons)
                                             | set(mapped.reasons))),
                    )
    # Fixture consumers and disposable command proofs use the same file
    # closure as release planning. Native process proofs are deferred by
    # verification's hermetic admission, never run inside containment.
    references = test_references(root)
    command_proofs = set(disposable_command_proofs(root))
    for entry in manifest_entries:
        for path in {str(entry.get(key) or "") for key in ("old_path", "new_path")} - {""}:
            consumers = file_obligations(root, references, path, exports=changed_test_exports(
                root, base, head, entry) if path.startswith("tests/") else None)
            if path in command_proofs:
                consumers.add(path)
            for module in consumers & (set(registry) | command_proofs):
                if module not in selected_by_module:
                    selected_by_module[module] = ImpactedTest(
                        module=module,
                        path=module if module in command_proofs else f"tests/{module}.py",
                        symbols=(), reasons=(f"{path}:file_consumer",))
    # A registry resolves the tests it cites by file and name, so a
    # changed, renamed or removed cited test selects the registry's check.
    registry_checks = citation_registry_checks(root, base, head, manifest_entries)
    for module, named in component_registry_checks(root, base, head, manifest_entries).items():
        registry_checks.setdefault(module, set()).update(named)
    for module, cited in sorted(registry_checks.items()):
        if module not in registry:
            continue
        prior = selected_by_module.get(module)
        selected_by_module[module] = ImpactedTest(
            module=module, path=f"tests/{module}.py",
            symbols=prior.symbols if prior else (),
            reasons=tuple(sorted(set(prior.reasons if prior else ())
                                 | {f"{path}:test_citation" for path in cited})))
    # Repository gates the deploy gate runs on this change: the structure
    # ratchet for any Python change, the prompt-registry pin when a template
    # registrar changed, and the literal drift gates whose surfaces the
    # change touches. They are exempt from verification's additions cap so a
    # wide change can never crowd them out (PR #960 shipped a stale template
    # pin because only the two declared modules ran, 2026-09-14).
    gate_modules = set()
    for module, reason in repository_gates(
        root, source_paths, manifest_entries, index=index,
    ).items():
        if module in registry and module not in selected_by_module:
            selected_by_module[module] = ImpactedTest(
                module=module, path=f"tests/{module}.py", symbols=(), reasons=(reason,))
            gate_modules.add(module)
    return VerificationRules(
        source_paths=tuple(source_paths), changed_symbols=symbols, selected=selected_by_module,
        gate_modules=frozenset(gate_modules), architecture_map=architecture_map,
        fanout=fanout, symbol_cap_exceeded=capped)


def select_change_checks(root: str | Path, base: str, head: str, *,
                         rules: VerificationRules | None = None) -> dict:
    """The one test selection for a change.

    Contained verification (plan_test_impact), the merge gate and the release
    gate (tools/release_gate.py --plan, through release_checks.candidate_scope)
    all call this, so they cannot select differently for the same change. It
    is the release rule set (plan_release_impact) plus verification's own
    rules (verification_rules). A blocked release plan stays blocked: every
    stage refuses the change for the same reason. Where a check runs stays
    each stage's choice; which checks the change owes does not.
    """
    scope = plan_release_impact(root, base, head)
    if scope.get("kind") != "focused":
        return scope
    root = Path(root)
    try:
        if rules is None:
            base = require_revision(base, operation="test_impact.base", stage=_STAGE)
            head = require_revision(head, operation="test_impact.head", stage=_STAGE)
            registry = _registered_modules(root, head)
            if registry is None:
                return scope
            rules = verification_rules(root, base, head, generate_manifest(root, base, head).entries,
                                       registry, strict=False)
    except (TestImpactError, GitInspectionError, RepositoryIndexError, OSError, SyntaxError,
            TypeError, ValueError) as exc:
        # Verification itself refuses a change it cannot inspect
        # (test_impact.inspection_failed), so no stage runs another selection.
        return {**scope, "verification_rules": {"unavailable": f"{type(exc).__name__}: {exc}"[:800]}}
    modules = list(scope.get("modules") or ())
    added = {module: list(item.reasons) for module, item in sorted(rules.selected.items())
             if module not in modules}
    return {**scope, "modules": [*modules, *added],
            "verification_rules": {
                "added": added, "changed_symbols": len(rules.changed_symbols),
                "symbol_cap_exceeded": rules.symbol_cap_exceeded,
                **({"reference_fanout": rules.fanout.fanout()} if rules.fanout else {})}}


def plan_test_impact(
    repository: str | Path,
    base_commit: str,
    head_commit: str,
    manifest_entries: Sequence[dict],
    declared_commands: Sequence[Sequence[str]],
    *,
    max_added_modules: int = MAX_ADDED_MODULES,
) -> TestImpactPlan:
    """Return the exact registered tests added to guarded verification.

    Per recovery plan P1.E (idea 01KZMC7J7RKBTFM7ZZYH4GAY30), an uncovered
    registered module is admitted into `additions` only when it is a member
    of the HERMETIC_MODULES allowlist read from the candidate head's
    tests/gate_manifest.json (the sole authority; a head with
    tools/test_gate.py present but no sibling manifest fails the whole plan
    closed) AND absent from the shared containment-hazard inventory
    (verification_preflight.hazardous_test_modules), which remains a
    backstop veto even over an allowlisted module. Every other uncovered
    module is deferred to the full deploy gate, which remains release
    authority for that tail: not-allowlisted or hazardous defers with reason
    `non_hermetic`; an allowlisted, clean module dropped purely by the
    additions cap defers with reason `over_cap`.
    """
    root = Path(repository)
    declared = tuple(tuple(str(arg) for arg in command)
                     for command in declared_commands)
    try:
        base = require_revision(
            base_commit, operation="test_impact.base", stage=_STAGE)
        head = require_revision(
            head_commit, operation="test_impact.head", stage=_STAGE)
        registry = _registered_modules(root, head)
        if registry is None:
            return TestImpactPlan((), (), (), (), (), (), declared)
        hermetic_modules = _hermetic_modules(root, head)
        rules = verification_rules(root, base, head, manifest_entries, registry)
        architecture_map = rules.architecture_map
        source_paths, symbols = rules.source_paths, rules.changed_symbols
        # One selection: the merge and release gates select with
        # select_change_checks, so verification selects exactly that set.
        # Where each check runs (here, deferred, or a gate shard) stays its own.
        selection = select_change_checks(root, base, head, rules=rules)
        if rules.fanout is not None:
            # Too wide to inspect: run what the composition gate would run.
            fallback = _gate_fallback(root, base, head, rules.fanout, scope=selection,
                                      declared=declared)
            return TestImpactPlan(
                source_paths=tuple(source_paths), changed_symbols=symbols,
                selected=(), covered=(), additions=(),
                deferred_modules=fallback[1], declared_commands=declared,
                architecture_map_version=(
                    architecture_map["version"] if architecture_map else None),
                architecture_map_digest=(
                    architecture_map["digest"] if architecture_map else None),
                gate_fallback=fallback[0],
            )
        selected_by_module = dict(rules.selected)
        if selection.get("kind") == "focused":
            for check in selection["modules"]:
                selected_by_module.setdefault(check, ImpactedTest(
                    module=check, path=check if check.startswith("tools/")
                    else f"tests/{check.split('.')[0]}.py",
                    symbols=(), reasons=("change_selection",)))
        gate_modules = set(rules.gate_modules)
        selected_tuple = tuple(
            selected_by_module[module] for module in sorted(selected_by_module))
        covered = tuple(item for item in selected_tuple
                        if _commands_cover(item.module, declared))
        uncovered = tuple(item for item in selected_tuple if item not in covered)
        hazardous = verification_preflight.hazardous_test_modules(str(root))
        proven = {item.module for item in uncovered
                  if item.module in hermetic_modules and item.module not in hazardous
                  and not _marker_hits_at(root, head, item.module)}
        allowed = tuple(item for item in uncovered if item.module in proven)
        non_hermetic = tuple(item for item in uncovered if item.module not in proven)
        gated = tuple(item for item in allowed if item.module in gate_modules)
        capped = tuple(item for item in allowed if item.module not in gate_modules)
        additions = gated + capped[:max_added_modules]
        over_cap = capped[max_added_modules:]
        deferred_modules = tuple(sorted(
            [DeferredModule(item.module, DEFERRED_NON_HERMETIC)
             for item in non_hermetic]
            + [DeferredModule(item.module, DEFERRED_OVER_CAP)
               for item in over_cap],
            key=lambda entry: entry.module,
        ))
        return TestImpactPlan(
            source_paths=tuple(source_paths), changed_symbols=symbols,
            selected=selected_tuple, covered=covered, additions=additions,
            deferred_modules=deferred_modules, declared_commands=declared,
            architecture_map_version=(
                architecture_map["version"] if architecture_map else None),
            architecture_map_digest=(
                architecture_map["digest"] if architecture_map else None),
        )
    except (GitInspectionError, RepositoryIndexError, OSError, SyntaxError,
            TypeError, ValueError) as exc:
        raise TestImpactError(
            "test_impact.inspection_failed", str(exc),
            "repair the candidate or gate registry so the committed Python "
            "references can be inspected, then retry the pipeline",
        ) from exc


def repository_gates(
    root: Path, source_paths: Sequence[str], manifest_entries: Sequence[dict],
    *, index: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Registered gate modules the deploy gate would run for this change.

    Returns module -> reason. Callers still apply the hermetic allowlist.
    """
    from . import verification_preflight
    changed = {str(path) for path in source_paths}
    for entry in manifest_entries:
        changed |= {str(entry.get(key) or "") for key in ("old_path", "new_path")} - {""}
    gates: dict[str, str] = {}
    python_changed = any(path.endswith(".py") and path.startswith(("agentos/", "tools/"))
                         for path in changed)
    if python_changed:
        # The lane module is the git-free, hermetic half of the ratchet; the
        # full module spawns git and stays the deploy gate's job.
        for module in ("test_structure_ratchet_lane", "test_structure_ratchet"):
            if (root / f"tests/{module}.py").is_file():
                gates[module] = "repository_gate:structure_ratchet"
                break
    gates.update(_mission_contract_gate(root, changed))
    if (root / "tests/test_prompt_registry.py").is_file():
        if index is None:
            index = build_repository_index(root, "HEAD", reference_names=())
        reach = _ReachIndex(index)
        registrars = {
            path for path, facts in reach.files.items()
            if any(call.get("target") == verification_preflight.PROMPT_REGISTRAR_MARKER[:-1]
                   for call in facts.get("calls", ()))
            and reach.deep(path) & changed
        }
        for path in sorted(changed | registrars):
            target = root / path
            if not path.endswith(".py") or not target.is_file():
                continue
            try:
                text = target.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if verification_preflight.PROMPT_REGISTRAR_MARKER in text:
                gates["test_prompt_registry"] = f"{path}:repository_gate:prompt_registry_pin"
                break
    for module, prefixes in sorted(verification_preflight.DRIFT_GATES.items()):
        if not (root / f"tests/{module}.py").is_file():
            continue
        if any(verification_preflight._covers(prefix, path) or verification_preflight._covers(path, prefix)
               for path in changed for prefix in prefixes):
            gates.setdefault(module, f"repository_gate:drift:{module}")
    return gates


def _mission_contract_gate(root: Path, changed: set[str]) -> dict[str, str]:
    """Select the mission .get census for any agentos/ Python change."""
    paths = sorted(path for path in changed
                   if path.startswith("agentos/") and path.endswith(".py"))
    if not paths or not (root / "tests/test_mission_contract.py").is_file():
        return {}
    return {"test_mission_contract": f"{paths[0]}:repository_gate:mission_get_census"}


def _gate_fallback(
    root: Path, base: str, head: str, fanout: ReferenceFanoutError, *, scope: dict | None = None,
    declared: Sequence[Sequence[str]] = (),
) -> tuple[GateFallback, tuple[DeferredModule, ...]]:
    """The composition gate's selection, shards and platforms for this candidate.

    Whole registered modules take the gate's calibrated lanes and its Fly
    placement (fly_gate.placement); other checks form the gate's pool groups.
    Unsupported contained-verification proofs retain their selection but defer
    to the deploy gate on a configured Mac. Returns all deferred identities.
    ``scope`` is the change's shared selection when the caller has it.

    A Linux shard leaves out a module that a ``declared`` command runs whole.
    The authored command stays and its result decides that module.
    Build 01M85CJ30S (2026-11-24) ran 33 modules twice: 1,055 s of 5,020 s.
    """
    from . import proof_stages
    from .runner import fly_gate
    if scope is None:
        scope = select_change_checks(root, base, head)
    if scope.get("kind") != "focused":
        raise _fallback_refusal(fanout, scope)
    checks = tuple(str(name) for name in scope.get("modules") or ())
    try:
        lanes, weights = _gate_lanes(root, head)
        registered = {module for lane in lanes for module in lane}
        whole = {name for name in checks
                 if "." not in name and not name.startswith("tools/") and name in registered}
        native = frozenset(module for module in whole
                           if "NativeCase" in _show(root, head, f"tests/{module}.py"))
        placed = fly_gate.placement(
            [[module for module in lane if module in whole] for lane in lanes],
            weights=weights, native_modules=native)
    except (GitInspectionError, OSError, TypeError, ValueError) as exc:
        raise _fallback_refusal(fanout, {
            "reason": "gate_placement_unavailable",
            "detail": f"{type(exc).__name__}: {exc}"}) from exc
    runs = _declared_whole_modules(declared)
    shards, cover = [], []
    for shard, platform, modules in placed:
        if platform == "linux":
            cover += [DeclaredCover(name, f"linux:{shard}", runs[name], tuple(declared[runs[name]]))
                      for name in modules if name in runs]
            modules = tuple(name for name in modules if name not in runs)
        if modules:
            shards.append(GateShard(shard, platform, modules, (
                *fly_gate.GATE_ENTRYPOINT, *fly_gate.shard_worker_args(shard, modules))))
    unsupported = (frozenset() if proof_stages.host_contains_verification()
                   else proof_stages.CONTAINED_VERIFICATION_CHECKS)
    deferred = tuple(DeferredCheck(
        name, DEFERRED_CONTAINED_VERIFICATION,
        "verification_containment_unavailable: this proof drives a real contained "
        "verification; a configured Mac deploy gate must run it")
        for name in checks if name in unsupported)
    groups: dict[str, list[str]] = {}
    for name in checks:
        if name in unsupported:
            continue
        if name not in whole and not ("." in name and name.split(".")[0] in whole):
            groups.setdefault(name.split(".")[0], []).append(name)
    for names in (groups[key] for key in sorted(groups)):
        names = [name for name in names if not any(
            name.startswith(parent + ".") for parent in names if parent != name)]
        shards.append(GateShard(None, "gate_host", tuple(names), (*GATE_POOL_WORKER, *names)))
    if not shards and not deferred and not cover:
        raise _fallback_refusal(fanout, {
            "reason": "no_executable_gate_checks", "detail": ", ".join(checks)})
    sharded = {name for item in shards for name in item.checks} | {item.check for item in cover}
    return GateFallback(
        base_commit=base, head_commit=head, manifest_digest=scope.get("manifest_digest"),
        fanout=fanout.fanout(), selection_reason=str(scope.get("reason") or ""),
        selected_checks=checks, shards=tuple(shards), deferred=deferred,
        declared_cover=tuple(cover),
    ), tuple(sorted([DeferredModule(module, DEFERRED_BROWSER_PROOF) for module in whole - sharded]
                    + [DeferredModule(item.check, item.reason) for item in deferred],
                    key=lambda item: item.module))


#: Options that keep ``python -m unittest tests.<name>`` running every test in
#: the module. Anything else (-k, -O, a class target, discover) does not count.
_WHOLE_MODULE_OPTIONS = frozenset({"-v", "--verbose", "-q", "--quiet", "-b", "--buffer",
                                   "-c", "--catch", "--locals"})
_WHOLE_MODULE_INTERPRETER_OPTIONS = frozenset({"-B", "-P", "-u"})


def _declared_whole_modules(declared: Sequence[Sequence[str]]) -> dict[str, int]:
    """Each test module a plain authored unittest command runs whole, by first command index."""
    runs: dict[str, int] = {}
    for index, command in enumerate(declared):
        runner, args = _command_runner([str(arg) for arg in command])
        start = args.index("-m") + 2 if "-m" in args else 0
        targets = args[start:]
        if (runner.startswith("python") and start and args[start - 1] == "unittest"
                and set(args[:start - 2]) <= _WHOLE_MODULE_INTERPRETER_OPTIONS
                and all(value in _WHOLE_MODULE_OPTIONS or re.fullmatch(r"tests\.\w+", value)
                        for value in targets)):
            for value in targets:
                if value not in _WHOLE_MODULE_OPTIONS:
                    runs.setdefault(value[len("tests."):], index)
    return runs


def _gate_lanes(root: Path, head: str) -> tuple[list[list[str]], dict[str, float]]:
    """Canonical lanes and Fly module weights from the candidate's gate manifest."""
    if _gate_manifest_registry(root, head) is None:
        raise ValueError(f"no gate manifest {GATE_MANIFEST} at {head}")
    payload = json.loads(_show(root, head, GATE_MANIFEST))
    weights = payload.get("fly_module_weights_seconds", {})
    if not isinstance(weights, dict):
        raise ValueError(f"{GATE_MANIFEST} fly_module_weights_seconds must be an object")
    return ([list(lane) for lane in payload["canonical_lanes"]],
            {str(name): float(value) for name, value in weights.items()})


def _fallback_refusal(fanout: ReferenceFanoutError, cause: Mapping[str, object]) -> TestImpactError:
    """Refuse verification, naming the selection cause and the fanout."""
    cause = {key: cause[key] for key in ("kind", "reason", "detail", "missing", "remedy")
             if key in cause}
    specifics = cause.get("missing") or cause.get("detail") or ""
    if isinstance(specifics, list):
        specifics = ", ".join(str(item) for item in specifics)
    summary = f"{cause.get('reason') or 'unknown'}: {specifics}" if specifics else str(
        cause.get("reason") or "unknown")
    return TestImpactError(
        REFERENCE_FANOUT_FALLBACK_UNAVAILABLE,
        f"composition-gate fallback selection failed ({summary[:200]}); {fanout.detail}",
        "repair the named composition-gate selection cause, or narrow the change so "
        "fewer registered modules reference changed symbols, then retry",
        evidence={"selection_cause": cause, "fanout": fanout.fanout()},
    )


def _verification_platform() -> str:
    return "macos" if sys.platform == "darwin" else "linux"


def _gate_fallback_results(
    fallback: GateFallback, observations: Sequence[dict], host: str,
    declared_observations: Sequence[dict] = (),
) -> tuple[list[dict[str, object]], bool, bool]:
    """Each fallback group's outcome; returns (results, complete, passed).

    A module left out of its shard takes the result of the authored command
    that runs it. A missing result is not_run, never passed.
    """
    results, observed = [], iter(observations)
    for item in fallback.shards:
        row: dict[str, object] = {"label": item.label, "platform": item.platform}
        observation = next(observed, None) if item.runs_on(host) else None
        if not item.runs_on(host):
            # macOS results are advisory (fly_gate.MACOS_RESULTS_ADVISORY), so
            # a Mac group this host cannot run does not make the fallback
            # incomplete; it is recorded and left to the merge gate's Mac group.
            row.update(status="advisory" if _macos_advisory(item) else "not_run",
                       reason=f"platform_unavailable: placed on macos, verification host is {host}")
        elif observation is None:
            row.update(status="not_run", reason="no_observation")
        else:
            row.update(status="passed" if _observation_ok(observation) else "failed",
                       exit_code=observation.get("exit_code"),
                       timed_out=bool(observation.get("timed_out")), executed_on=host)
        results.append(row)
    for cover in fallback.declared_cover:
        observation = (declared_observations[cover.command_index]
                       if cover.command_index < len(declared_observations) else None)
        row = {"label": cover.label, "platform": "declared", "shard": cover.shard,
               "command_index": cover.command_index}
        if observation is None:
            row.update(status="not_run", reason="no_observation")
        else:
            row.update(status="passed" if _observation_ok(observation) else "failed",
                       exit_code=observation.get("exit_code"),
                       timed_out=bool(observation.get("timed_out")), executed_on=host)
        results.append(row)
    # These proofs have no local observation or verdict; normal gate coverage remains owed.
    results.extend({"label": f"pool:{item.check}", "status": "deferred", **item.to_dict()}
                   for item in fallback.deferred)
    complete = all(row["status"] != "not_run" for row in results)
    return results, complete, complete and all(
        row["status"] in ("passed", "advisory", "deferred") for row in results)


def _macos_advisory(item) -> bool:
    from .runner import fly_gate
    return item.platform == "macos" and bool(getattr(fly_gate, "MACOS_RESULTS_ADVISORY", False))


def run_verification_commands(
    runner,
    commands: Sequence[Sequence[str]],
    *,
    cwd: Path,
    base_commit: str,
    head_commit: str,
    manifest_digest: str,
    manifest: dict,
    network: bool,
    destinations: Sequence[str] | None = None,
    timeout_seconds: float | None = None,
) -> list[dict]:
    """Run one assembled command plan and return canonical observation dicts.

    `timeout_seconds` is the mission's budget. Receipts record it; it never
    ends a command or changes a verdict.
    """
    budget = {} if timeout_seconds is None else {
        "timeout_seconds": float(timeout_seconds)}
    observations = []
    for command in commands:
        observation = runner.run(
            argv=list(command), cwd=cwd, base_commit=base_commit,
            head_commit=head_commit, manifest_digest=manifest_digest,
            manifest=manifest, network=network,
            destinations=(list(destinations)
                          if destinations is not None else None),
            **budget,
        )
        record = observation.to_dict()
        record["seal"] = verification_seal(
            cwd=cwd, head_commit=head_commit, network=network)
        observations.append(record)
    return observations


def execute_impacted_verification(
    runner,
    *,
    repository: str | Path,
    changed_manifest,
    manifest_payload: dict,
    payload: dict,
    destinations: Sequence[str] | None = None,
) -> VerificationExecution:
    """Plan and run one candidate's authored plus impacted command closure.

    `manifest_payload` is the caller's already-materialized manifest dict:
    verification and review must observe the SAME manifest object, so this
    seam forwards it instead of re-deriving a fresh copy from
    `changed_manifest.to_dict()` (which parses canonical JSON anew per call).
    """
    try:
        plan = plan_test_impact(
            repository, changed_manifest.base_commit,
            changed_manifest.head_commit, changed_manifest.entries,
            payload.get("verification_commands") or [],
        )
    except TestImpactError as exc:
        finding = exc.to_event()
        return VerificationExecution(
            observations=[], ok=False, blocked=exc.blocking_reason(),
            failure_evidence=json.dumps(finding, sort_keys=True),
            event_kind="verification.test_impact_blocked", event=finding,
        )
    host = _verification_platform()
    observations = run_verification_commands(
        runner, plan.commands_on(host), cwd=Path(repository),
        base_commit=changed_manifest.base_commit,
        head_commit=changed_manifest.head_commit,
        manifest_digest=changed_manifest.digest,
        manifest=manifest_payload,
        network=bool(payload.get("network")), destinations=destinations,
        timeout_seconds=verification_budget_seconds(payload),
    )
    ok = all(_observation_ok(item) for item in observations)
    blocked = (stale_unwritable_test_remedy(
        plan, observations, payload.get("writable_paths") or [],
    ) or "verification failed")
    failure_evidence = verification_failure_text(observations)
    event = plan.to_event()
    fallback = getattr(plan, "gate_fallback", None)
    if fallback is not None:
        start = len(plan.declared_commands) + len(plan.additions)
        results, complete, passed = _gate_fallback_results(
            fallback, observations[start:], host, observations[:len(plan.declared_commands)])
        event.setdefault("gate_fallback", fallback.to_dict()).update(
            verification_host=host, results=results, complete=complete, passed=passed)
        unproven = [row for row in results if row["status"] not in ("passed", "advisory", "deferred")]
        if unproven:
            ok = False
            blocked = ("reference-fanout composition-gate fallback "
                       + ("failed: " if complete else "incomplete: ")
                       + "; ".join(f"{row['label']} {row['status']}" for row in unproven))[:400]
            failure_evidence = "\n\n".join(filter(None, [failure_evidence, *(
                f"gate fallback group {row['label']} not run: {row['reason']}"
                for row in unproven if row["status"] == "not_run")]))
    return VerificationExecution(
        observations=observations, ok=ok, blocked=blocked,
        failure_evidence=failure_evidence,
        event_kind="verification.test_impact_selected", event=event,
    )


def verification_budget_seconds(payload: dict) -> float:
    """The mission's limits.timeout_seconds, with the service's 3600 default."""
    from .mission_contract import mission_contract
    seconds = mission_contract(payload).limits.timeout_seconds
    return float(3600 if seconds is None else seconds)


def receipt_timeout_seconds(receipt: dict, payload: dict) -> float:
    """The budget a mission's receipt must bind to be reused.

    Receipts recorded before missions passed their budget carry the runner's
    old 600-second default. The value never changed a verdict, so those
    in-flight receipts stay valid.
    """
    recorded = (receipt.get("binding") or {}).get("timeout_seconds")
    if recorded == LEGACY_RECEIPT_TIMEOUT_SECONDS:
        return LEGACY_RECEIPT_TIMEOUT_SECONDS
    return verification_budget_seconds(payload)


def stale_unwritable_test_remedy(
    plan: TestImpactPlan,
    observations: Sequence[dict],
    writable_paths: Sequence[str],
) -> str | None:
    """Name an omitted fixture only when its added command proves staleness."""
    start = len(plan.declared_commands)
    stale = []
    for item, observation in zip(plan.additions, observations[start:]):
        if _observation_ok(observation) or _path_allowed(item.path, writable_paths):
            continue
        output = (str(observation.get("stdout_tail") or "") + "\n"
                  + str(observation.get("stderr_tail") or ""))
        if not _fixture_reference_failed(item, output):
            continue
        stale.append(item.path)
    if not stale:
        return None
    paths = ", ".join(stale)
    return (
        f"impacted fixture {paths} still references a changed or removed "
        "callable and is outside writable_paths; amend the mission spec to "
        f"grant {paths}, approve the new digest, then retry"
    )[:400]


def _fixture_reference_failed(item: ImpactedTest, output: str) -> bool:
    """Match the missing name, not incidental words in traceback frames."""
    frame = ""
    fixture_seen = False
    for line in output.splitlines():
        if line.startswith("Traceback (most recent call last):"):
            frame, fixture_seen = "", False
        location = re.match(r'  File "([^"]+)", line \d+', line)
        if location:
            frame = location[1]
            fixture_seen |= frame == item.path or frame.endswith("/" + item.path)
        missing = _MISSING_REFERENCE.match(line)
        if not missing or missing[1] not in item.symbols:
            continue
        if frame == item.path or frame.endswith("/" + item.path):
            return True
        # unittest.mock reports an absent patch target from its own frame.
        if ("does not have the attribute" in line and fixture_seen
                and frame.endswith("/unittest/mock.py")):
            return True
    return False


def verification_failure_text(observations: Sequence[dict]) -> str:
    parts = []
    for observation in observations:
        if _observation_ok(observation):
            continue
        parts.append(
            f"$ {' '.join(observation['argv'])}\n"
            f"exit code: {observation['exit_code']}"
            + (" (TIMED OUT)" if observation["timed_out"] else "")
            + f"\n--- stdout tail ---\n{observation['stdout_tail'][-2000:]}"
            + f"\n--- stderr tail ---\n{observation['stderr_tail'][-2000:]}"
        )
    return "\n\n".join(parts)


def _git(
    repository: Path, args: list[str], *, ok_returncodes: tuple[int, ...] = (0,),
) -> bytes:
    return capture(
        args, cwd=repository, operation=f"test_impact.{args[0]}", stage=_STAGE,
        env=READ_ONLY_ENV, config=READ_ONLY_CONFIG,
        ok_returncodes=ok_returncodes,
    )


def _show(repository: Path, commit: str, path: str) -> str:
    return decode_text(
        _git(repository, ["show", f"{commit}:{path}"]),
        operation="test_impact.show", stage=_STAGE,
    )


def _gate_manifest_registry(
    repository: Path, head: str,
) -> tuple[frozenset[str], frozenset[str]] | None:
    """Read+validate tests/gate_manifest.json at `head`, when present.

    Returns `(registered_modules, hermetic_modules)` derived from the
    manifest's canonical_lanes/hermetic_modules, or None when the manifest
    is absent at `head` -- the signal for _registered_modules/
    _hermetic_modules to fail closed: tests/gate_manifest.json is the sole
    authority for this data, with no literal fallback. Shape checks mirror
    tools/test_gate.py._validate_gate_manifest's JSON-shape rules;
    module-domain checks (non-string, missing 'test_' prefix, duplicate)
    mirror the rules tools/test_gate.py enforces, so a malformed manifest
    fails closed with an equivalently clear, cause-naming error.
    """
    present = decode_text(
        _git(repository, ["ls-tree", "-z", "--name-only", head, "--",
                          GATE_MANIFEST]),
        operation="test_impact.ls_tree", stage=_STAGE,
    )
    if not present:
        return None
    if present != f"{GATE_MANIFEST}\0":
        raise ValueError(f"ambiguous gate manifest identity: {present!r}")
    raw = _show(repository, head, GATE_MANIFEST)
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"malformed gate manifest {GATE_MANIFEST}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(
            f"malformed gate manifest {GATE_MANIFEST}: not a JSON object")
    lanes_raw = payload.get("canonical_lanes")
    hermetic_raw = payload.get("hermetic_modules")
    if not isinstance(lanes_raw, list) or not lanes_raw:
        raise ValueError(
            f"malformed gate manifest {GATE_MANIFEST}: canonical_lanes "
            "missing or empty")
    for lane in lanes_raw:
        if not isinstance(lane, list) or any(
                not isinstance(module, str) or not module for module in lane):
            raise ValueError(
                f"malformed gate manifest {GATE_MANIFEST}: canonical_lanes "
                "entries must be lists of non-empty strings")
    if not isinstance(hermetic_raw, list) or any(
            not isinstance(module, str) or not module for module in hermetic_raw):
        raise ValueError(
            f"malformed gate manifest {GATE_MANIFEST}: hermetic_modules "
            "must be a list of non-empty strings")
    registered = [module for lane in lanes_raw for module in lane]
    if not registered:
        raise ValueError(
            f"malformed gate manifest {GATE_MANIFEST}: canonical_lanes has "
            "no registered modules")
    return (
        frozenset(_validated_manifest_modules(registered, "canonical_lanes")),
        frozenset(_validated_manifest_modules(hermetic_raw, "hermetic_modules")),
    )


def _validated_manifest_modules(modules: list[str], field: str) -> list[str]:
    unprefixed = [module for module in modules if not module.startswith("test_")]
    if unprefixed:
        raise ValueError(
            f"gate manifest {GATE_MANIFEST} {field} is malformed: member "
            f"{unprefixed[0]!r} does not start with 'test_'")
    if len(modules) != len(set(modules)):
        duplicate = next(
            module for module in modules if modules.count(module) > 1)
        raise ValueError(
            f"gate manifest {GATE_MANIFEST} {field} is malformed: duplicate "
            f"member {duplicate!r}")
    return modules


def _registered_modules(
    repository: Path, head: str,
) -> frozenset[str] | None:
    present = decode_text(
        _git(repository, ["ls-tree", "-z", "--name-only", head, "--",
                          GATE_REGISTRY]),
        operation="test_impact.ls_tree", stage=_STAGE,
    )
    if not present:
        return None
    if present != f"{GATE_REGISTRY}\0":
        raise ValueError(f"ambiguous gate registry identity: {present!r}")
    manifest = _gate_manifest_registry(repository, head)
    if manifest is None:
        raise ValueError(
            f"no gate manifest {GATE_MANIFEST} at {head}: {GATE_REGISTRY} "
            "is present but has no fallback lane/hermetic-module data")
    return manifest[0]


# -- hermetic_modules marker scan --------------------------------------------
#
# A test module may be added to contained verification only when it is proven
# hermetic: listed in tests/gate_manifest.json hermetic_modules and free of the
# marker families below. The scan runs where the list is used, so a listed
# module that gains a marker is deferred to the gate from then on. Until
# 2026-11-11 a pinned test failed the merge gate for it instead: 22 red gates
# in five days, six of them for one edited test file.

#: [A] raw substring -- absolute host paths.
_MARKER_FAMILY_A = (
    "/private", "/tmp", "/Users", "/bin/", "/usr/", "/etc/", "/var/", "/opt/",
)
#: [B] raw substring -- state-root references.
_MARKER_FAMILY_B = ("AGENTOS_STATE_ROOT", "state_root", ".local/state")
#: [C] raw substring -- network.
_MARKER_FAMILY_C = (
    "socket", "urllib.request", "urllib.error", "http.client", "http.server",
    "ftplib", "smtplib", "poplib", "imaplib", "telnetlib", "xmlrpc",
    "aiohttp", "websocket",
)
#: [D] raw substring -- process/script spawning.
_MARKER_FAMILY_D = (
    "subprocess", "Popen", "os.system", "os.popen", "os.spawn", "os.exec",
    "os.fork", "posix_spawn", "multiprocessing", "__import__", "chmod",
    "S_IX", "#!/", "X_OK",
)
#: [E] AST -- non-relative import reaching one of these dotted paths (or a
#: submodule of one), unless the dotted path is itself exempted below.
_FAMILY_E_BANNED = ("ssl", "pty", "requests", "socketserver", "websockets",
                    "urllib")
_FAMILY_E_EXEMPT = ("urllib.parse", "http", "http.cookies")
#: [F] AST -- os.environ mutation call heads keyed on an AGENTOS_ constant.
_FAMILY_F_ENVIRON_METHODS = ("setdefault", "pop", "update")
_FAMILY_F_ENV_FUNCS = ("setenv", "putenv", "unsetenv", "delenv")


def _dotted_is_family_e_hit(dotted: str) -> bool:
    if any(dotted == exempt or dotted.startswith(exempt + ".")
           for exempt in _FAMILY_E_EXEMPT):
        return False
    return any(dotted == banned or dotted.startswith(banned + ".")
               for banned in _FAMILY_E_BANNED)


def _family_e_hit(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(_dotted_is_family_e_hit(alias.name) for alias in node.names):
                return True
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                continue
            base = node.module or ""
            imports = [
                base if alias.name == "*" else f"{base}.{alias.name}"
                for alias in node.names
            ]
            if any(_dotted_is_family_e_hit(dotted) for dotted in imports):
                return True
    return False


def _is_agentos_string(node: ast.AST | None) -> bool:
    return (isinstance(node, ast.Constant) and isinstance(node.value, str)
            and node.value.startswith("AGENTOS_"))


def _is_agentos_name(name: object) -> bool:
    return isinstance(name, str) and name.startswith("AGENTOS_")


def _targets_environ(node: ast.AST) -> bool:
    """True when `node` is an expression referring to os.environ."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value in ("os.environ", "environ")
    if isinstance(node, ast.Attribute) and node.attr == "environ":
        return isinstance(node.value, ast.Name) and node.value.id == "os"
    return isinstance(node, ast.Name) and node.id == "environ"


def _dict_has_agentos_key(node: ast.AST) -> bool:
    return (isinstance(node, ast.Dict)
            and any(_is_agentos_string(key) for key in node.keys if key is not None))


def _value_exprs_have_agentos_key(
    exprs: list[ast.expr], keywords: list[ast.keyword],
) -> bool:
    """True when a positional dict/kwargs value or a bare keyword carries an
    AGENTOS_-prefixed key -- covers patch.dict's three argument-passing
    forms (positional dict, values= keyword, **kwargs expansion) and
    os.environ.update's equivalent forms."""
    if any(_dict_has_agentos_key(expr) for expr in exprs):
        return True
    for keyword in keywords:
        if keyword.arg in (None, "values"):
            if _dict_has_agentos_key(keyword.value):
                return True
        elif _is_agentos_name(keyword.arg):
            return True
    return False


def _is_patch_dict_call(call: ast.Call) -> bool:
    func = call.func
    if not (isinstance(func, ast.Attribute) and func.attr == "dict"):
        return False
    base = func.value
    if isinstance(base, ast.Name):
        return base.id == "patch"
    return isinstance(base, ast.Attribute) and base.attr == "patch"


def _family_f_call_hit(call: ast.Call) -> bool:
    func = call.func
    attr = func.attr if isinstance(func, ast.Attribute) else None
    name = attr if attr is not None else (
        func.id if isinstance(func, ast.Name) else None)
    if (attr in ("setdefault", "pop") and isinstance(func, ast.Attribute)
            and _targets_environ(func.value)):
        return bool(call.args) and _is_agentos_string(call.args[0])
    if (attr == "update" and isinstance(func, ast.Attribute)
            and _targets_environ(func.value)):
        return _value_exprs_have_agentos_key(call.args, call.keywords)
    if attr == "dict" and _is_patch_dict_call(call):
        if not call.args or not _targets_environ(call.args[0]):
            return False
        return _value_exprs_have_agentos_key(call.args[1:], call.keywords)
    if name in _FAMILY_F_ENV_FUNCS:
        return bool(call.args) and _is_agentos_string(call.args[0])
    return False


def _family_f_hit(tree: ast.AST) -> bool:
    """[F] os.environ mutation keyed on an AGENTOS_-prefixed constant.

    Subscript store/del is caught by walking every Subscript node with a
    Store/Del context, rather than enumerating Assign/AnnAssign/AugAssign
    target lists by hand: ast gives every nested target (tuple/list
    destructuring, chained assignment targets, augmented-assignment and
    annotated-assignment targets, del targets) the correct Store/Del ctx
    regardless of nesting depth, so a single structural check covers every
    assignment context without re-deriving Python's own target enumeration.
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
            if _targets_environ(node.value) and _is_agentos_string(node.slice):
                return True
        elif isinstance(node, ast.Call) and _family_f_call_hit(node):
            return True
    return False


def _code_without_comments_or_docstrings(source: str) -> str:
    """Return `source` re-rendered with comments and module, class and
    function docstrings removed. Every other string literal is kept, so a
    code path or spawn target such as Path("/tmp/x") still reaches the
    substring families."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                                 ast.AsyncFunctionDef)):
            continue
        body = node.body
        if (body and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)):
            node.body = body[1:] or [ast.Pass()]
    # ast.unparse never emits comments, so they drop out with the re-render.
    return ast.unparse(tree)


def hermetic_marker_hits(module: str, source: str) -> int:
    """Return the count of forbidden-marker families [A]-[H] that hit.

    Families [A]-[D] match code only (comments and docstrings removed);
    families [E]-[H] see the full source. A module is hermetic only when
    this returns 0.
    """
    hits = 0
    code = _code_without_comments_or_docstrings(source)
    for family in (_MARKER_FAMILY_A, _MARKER_FAMILY_B, _MARKER_FAMILY_C,
                  _MARKER_FAMILY_D):
        if any(marker in code for marker in family):
            hits += 1
    tree = ast.parse(source)
    if _family_e_hit(tree):
        hits += 1
    if _family_f_hit(tree):
        hits += 1
    if verification_preflight._source_is_hazardous(source):
        hits += 1
    if module in verification_preflight.CANDIDATE_MUTATING_MODULES:
        hits += 1
    return hits


def _marker_hits_at(repository: Path, head: str, module: str) -> int:
    """Marker families that hit the module's source at `head`; unreadable counts as a hit."""
    try:
        return hermetic_marker_hits(module, _show(repository, head, f"tests/{module}.py"))
    except Exception:  # a file git cannot show, or source that does not parse
        return 1


def _hermetic_modules(repository: Path, head: str) -> frozenset[str]:
    """Return the proven-hermetic HERMETIC_MODULES allowlist at `head`.

    Read exclusively from tests/gate_manifest.json at `head` via
    `_gate_manifest_registry`; a missing manifest fails closed with a
    cause-naming ValueError rather than substituting any default. An empty
    allowlist is legal: it means no module is proven hermetic, so every
    uncovered module defers.
    """
    manifest = _gate_manifest_registry(repository, head)
    if manifest is None:
        raise ValueError(
            f"no gate manifest {GATE_MANIFEST} at {head}: cannot resolve "
            "hermetic modules without it")
    return manifest[1]


def _changed_symbols(
    repository: Path, base: str, head: str, entries: Sequence[dict],
) -> tuple[list[str], dict[str, set[str]]]:
    source_paths, reasons, _ = _changed_definitions(repository, base, head, entries)
    return source_paths, reasons


def _changed_definitions(
    repository: Path, base: str, head: str, entries: Sequence[dict],
) -> tuple[list[str], dict[str, set[str]], dict[str, set[tuple[str, str]]]]:
    """Changed sources, each changed name's reasons, and its definitions.

    A definition is (file, qualified name). A removed call target stands
    for every definition of that name in the same file.
    """
    source_paths = []
    reasons: dict[str, set[str]] = {}
    definitions: dict[str, set[tuple[str, str]]] = {}
    for entry in entries:
        old_path = str(entry.get("old_path") or "")
        new_path = str(entry.get("new_path") or "")
        paths = {path for path in (old_path, new_path)
                 if path.endswith(".py") and not path.startswith("tests/")}
        if not paths:
            continue
        source_paths.extend(paths)
        old_source = (_show(repository, base, old_path)
                      if _tree_blob(entry, "before", old_path) else "")
        new_source = (_show(repository, head, new_path)
                      if _tree_blob(entry, "after", new_path) else "")
        old_tree = ast.parse(old_source, filename=old_path or "<absent>")
        new_tree = ast.parse(new_source, filename=new_path or "<absent>")
        old_callables = _callables(old_tree)
        new_callables = _callables(new_tree)
        source_label = new_path or old_path
        for qualified in sorted(set(old_callables) | set(new_callables)):
            before = old_callables.get(qualified)
            after = new_callables.get(qualified)
            if before == after:
                continue
            change = ("added" if before is None else
                      "removed" if after is None else "changed")
            _add_reason(reasons, qualified.rsplit(".", 1)[-1],
                        f"{source_label}:callable_{change}:{qualified}")
            definitions.setdefault(qualified.rsplit(".", 1)[-1], set()).add(
                (source_label, qualified))
        if old_source and new_source:
            local = {name.rsplit(".", 1)[-1]
                     for name in set(old_callables) | set(new_callables)}
            old_targets = _call_target_scopes(old_tree, local)
            new_targets = _call_target_scopes(new_tree, local)
            for scope in sorted(set(old_targets) & set(new_targets)):
                for symbol in sorted(old_targets[scope]):
                    if old_targets[scope][symbol] <= new_targets[scope][symbol]:
                        continue
                    _add_reason(reasons, symbol,
                                f"{source_label}:call_target_removed:{scope}")
                    definitions.setdefault(symbol, set()).update(
                        (source_label, qualified)
                        for qualified in set(old_callables) | set(new_callables)
                        if qualified.rsplit(".", 1)[-1] == symbol)
    return sorted(set(source_paths)), reasons, definitions


def _tree_blob(entry: dict, side: str, path: str) -> bool:
    descriptor = entry.get(side)
    return bool(path and isinstance(descriptor, dict)
                and descriptor.get("present")
                and str(descriptor.get("mode")) in _BLOB_MODES)


def _add_reason(reasons: dict[str, set[str]], symbol: str, reason: str) -> None:
    reasons.setdefault(symbol, set()).add(reason)


_LOADER_CALLS = frozenset({
    "import_module", "spec_from_file_location", "__import__", "run_path",
    "run_module", "SourceFileLoader",
})


class _ReachIndex:
    """Which repository files a test can obtain Python objects from.

    Edges are static imports plus loads by path: a test's string constant
    that names a non-test repository file (a subprocess argv or a
    spec_from_file_location path), or, in any file, a string inside an
    import-machinery call. A loader call with no string at all is opaque:
    it can load anything, so a test near it keeps the lexical rule.
    """

    def __init__(self, index: Mapping[str, Any]) -> None:
        self.files = {
            str(entry["path"]): entry for entry in index.get("files", ())
            if isinstance(entry, Mapping)
            and str(entry.get("path") or "").endswith(".py")}
        self.modules = {str(entry.get("module")): path
                        for path, entry in self.files.items()}
        self.stems: dict[str, set[str]] = {}
        self.dirs: dict[str, set[str]] = {}
        for path in self.files:
            parts = _module_parts(path)
            if parts:
                self.stems.setdefault(parts[-1], set()).add(path)
            for parent in PurePosixPath(path).parents:
                if str(parent) != ".":
                    self.dirs.setdefault(str(parent), set()).add(path)
        self.opaque: set[str] = set()
        self.loaded: dict[str, set[str]] = {}
        self.edges = {path: self._edges(path, entry)
                      for path, entry in self.files.items()}
        self._deep: dict[str, set[str]] = {}

    def resolve(self, dotted: str) -> set[str]:
        # Tests and tools import siblings by bare name from their directory.
        found = {self.modules[name] for name in
                 (dotted, f"tests.{dotted}", f"tools.{dotted}")
                 if name in self.modules}
        for path in tuple(found):
            for parent in PurePosixPath(path).parents:
                if str(parent / "__init__.py") in self.files:
                    found.add(str(parent / "__init__.py"))
        return found

    def _denoted(self, tokens: set[str]) -> set[str]:
        return {path for token in tokens for path in self.stems.get(token, ())
                if set(_module_parts(path)) <= tokens
                or ("py" in tokens and tokens <= {token, "py"})}

    def _edges(self, path: str, entry: Mapping[str, Any]) -> set[str]:
        found: set[str] = set()
        strings: dict[tuple, set[str]] = {}
        for fact in entry.get("references", ()):
            if fact.get("kind") == "string":
                loc = fact.get("location") or {}
                key = (loc.get("line"), loc.get("column"),
                       loc.get("end_line"), loc.get("end_column"))
                strings.setdefault(key, set()).add(str(fact.get("name")))
        if path.startswith("tests/"):
            for tokens in strings.values():
                found |= {target for target in self._denoted(tokens)
                          if not target.startswith("tests/")}
        for call in entry.get("calls", ()):
            if call.get("target") not in _LOADER_CALLS:
                continue
            loc = call.get("location") or {}
            inside = [tokens for key, tokens in strings.items()
                      if loc.get("line", 0) <= (key[0] or 0) <= loc.get("end_line", 0)]
            if not inside:
                self.opaque.add(path)
            for tokens in inside:
                found |= self._denoted(tokens)
                for directory, members in self.dirs.items():
                    if (PurePosixPath(directory).name in tokens
                            and tokens <= set(PurePosixPath(directory).parts)):
                        found |= members
        self.loaded[path] = set(found)
        for fact in entry.get("imports", ()):
            module, name = str(fact.get("module") or ""), fact.get("name")
            found |= self.resolve(module)
            if name and name != "*":
                found |= self.resolve(f"{module}.{name}")
        found.discard(path)
        return found

    def near(self, test_path: str) -> set[str]:
        """The test, its tests/ helpers, and every file those load directly."""
        local = self._closure(test_path, lambda target: target.startswith("tests/"))
        return local.union(*(self.edges.get(path, set()) for path in local))

    def deep(self, test_path: str) -> set[str]:
        if test_path not in self._deep:
            self._deep[test_path] = self._closure(test_path, lambda target: True)
        return self._deep[test_path]

    def reexported(self, start: set[str], symbol: str) -> set[str]:
        """Follow re-exports of `symbol` and module-object imports.

        `from M import symbol` (or `*`) re-exports the name; `import M` and
        `from package import M` expose every attribute of M, so a dotted
        patch target like "pkg.host.alias_mod.symbol" still binds.
        """
        seen, stack = set(start), list(start)
        while stack:
            entry = self.files.get(stack.pop(), {})
            for fact in entry.get("imports", ()):
                module, name = str(fact.get("module") or ""), fact.get("name")
                if name in (symbol, "*"):
                    targets = self.resolve(module)
                elif name is None:
                    targets = self.resolve(module)
                else:
                    targets = self.resolve(f"{module}.{name}")
                for target in targets:
                    if target not in seen:
                        seen.add(target)
                        stack.append(target)
        return seen

    def _closure(self, start: str, follow) -> set[str]:
        seen, stack = {start}, [start]
        while stack:
            for target in self.edges.get(stack.pop(), ()):
                if target not in seen and follow(target):
                    seen.add(target)
                    stack.append(target)
        return seen


def _module_parts(path: str) -> list[str]:
    parts = list(PurePosixPath(path).with_suffix("").parts)
    return parts[:-1] if parts and parts[-1] == "__init__" else parts


def _binds(reach: _ReachIndex, test_path: str, sources: set[str],
           holders: set[tuple[str, str]], *, strict: bool = False) -> bool:
    """Whether the test's use of a changed name can refer to its definition.

    A bare-name match alone is not enough: `unittest.main` is not a tool's
    `main`, and `.run()` is not every class's `run`. Keep the lexical rule
    whenever the binding cannot be proven absent: an absent source (deleted
    or renamed), a test with no static provenance, or an opaque loader next
    to the test. Otherwise each (file, holder) pair names a defining file and
    the top-level name holding the definition: the class for a method, the
    function itself otherwise. The test, its helpers, or a file they load
    directly must import that file, from-import the holder, or reach it
    through re-exports of the holder. Reaching the file only through some
    other module's imports does not count.
    """
    near = reach.near(test_path)
    if not strict and (not sources or not sources <= reach.files.keys()
            or all(path.startswith("tests/") for path in near)
            or near & reach.opaque):
        return True
    if strict:
        # Colliding names need an import of the holder or module, or a
        # denoted load/patch path. Importing some other member is insufficient.
        local = reach._closure(test_path, lambda target: target.startswith("tests/"))
        near = local.union(*(reach.loaded.get(path, set()) for path in local))
    reached: dict[str, set[str]] = {}
    for path, name in sorted(holders):
        if name not in reached:
            reached[name] = reach.reexported(near, name)
        if path in reached[name]:
            return True
    return False


def _sources_absent(index: Mapping[str, Any], source_paths: Sequence[str]) -> bool:
    """Whether some changed source file is missing from the head tree."""
    present = {str(entry.get("path")) for entry in index.get("files", ())
               if isinstance(entry, Mapping)}
    return any(path.endswith(".py") and path not in present for path in source_paths)


def _binds_across(reach: _ReachIndex, base: _ReachIndex | None, test_path: str,
                  sources: set[str], holders: set[tuple[str, str]], *,
                  strict: bool = False) -> bool:
    """Bind present sources in the head tree and deleted ones in the base tree.

    A deleted or renamed file has no definition left in the head tree, so a
    bare name there cannot be proven unrelated. The base tree still holds the
    file: a test that could not reach it there could not use it. The head
    test keeps the lexical rule when it has no static provenance or sits next
    to an opaque loader; a test new in the head tree has no provenance in the
    base tree, so it keeps it too. Tests that still name the deleted path are
    selected by the file obligations in plan_test_impact.
    2026-11-08: deleting tools/epoch.py matched 422 modules through
    `unittest.main`.
    """
    absent = {source for source in sources if source not in reach.files}
    if not absent or base is None:
        return _binds(reach, test_path, sources, holders, strict=strict)
    present = sources - absent
    if present and _binds(reach, test_path, present,
                          {holder for holder in holders if holder[0] in present}, strict=strict):
        return True
    near = reach.near(test_path)
    if not strict and (near & reach.opaque or all(path.startswith("tests/") for path in near)):
        return True
    return _binds(base, test_path, absent,
                  {holder for holder in holders if holder[0] in absent}, strict=strict)


def _reason_definitions(
    reasons: Mapping[str, set[str]],
) -> dict[str, set[tuple[str, str]]]:
    """(file, qualified name) definitions read from the reasons alone.

    Without the source trees a removed call target stands for its own name.
    """
    found: dict[str, set[tuple[str, str]]] = {}
    for symbol, texts in reasons.items():
        for reason in texts:
            path, kind, qualified = reason.rsplit(":", 2)
            found.setdefault(symbol, set()).add(
                (path, qualified if kind.startswith("callable_") else symbol))
    return found


def _index_reference_candidates(
    index: Mapping[str, Any], reasons: Mapping[str, set[str]],
    source_paths: Sequence[str], registered: frozenset[str],
    definitions: Mapping[str, set[tuple[str, str]]] | None = None,
    base_index: Mapping[str, Any] | None = None,
) -> dict[str, tuple[str, ...]]:
    """Registered test modules whose references bind to a changed symbol."""
    if definitions is None:
        definitions = _reason_definitions(reasons)
    reach = _ReachIndex(index)
    base = _ReachIndex(base_index) if base_index is not None else None
    modules: dict[str, set[str]] = {}
    for tree in (reach, base):
        for entry in tree.files.values() if tree is not None else ():
            for fact in entry.get("symbols", ()):
                if fact.get("kind") in {"function", "async_function", "class"}:
                    modules.setdefault(str(fact["name"]), set()).add(str(entry["module"]))
    collisions = {name for name, owners in modules.items() if len(owners) > 1}
    selected = {}
    for path, entry in sorted(reach.files.items()):
        module = posixpath.basename(path)[:-3]
        if not (path.startswith("tests/test_") and module in registered):
            continue
        named = {str(fact.get("name")) for fact in entry.get("references", ())
                 if isinstance(fact, Mapping)} & set(reasons)
        used = {str(fact.get("name")) for fact in entry.get("references", ())}
        named.update(str(fact["name"]) for fact in entry.get("imports", ())
                     if fact.get("name") in reasons and fact.get("alias") in used)
        bound = tuple(sorted(
            symbol for symbol in named if _binds_across(
                reach, base, path,
                {source for source in source_paths for reason in reasons[symbol]
                 if reason.startswith(source + ":")},
                {(source, qualified.split(".", 1)[0])
                 for source, qualified in definitions.get(symbol, ())},
                strict=symbol in collisions)))
        if bound:
            selected[module] = bound
    if len(selected) > MAX_REFERENCE_CANDIDATES:
        raise ReferenceFanoutError(selected, definitions)
    return selected


def _widest_symbols(
    selected: Mapping[str, tuple[str, ...]],
    definitions: Mapping[str, set[tuple[str, str]]],
) -> list[dict[str, object]]:
    """The five changed symbols bound by the most modules, with definitions."""
    counts: dict[str, int] = {}
    for bound in selected.values():
        for symbol in bound:
            counts[symbol] = counts.get(symbol, 0) + 1
    widest = []
    for symbol, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:5]:
        files: dict[str, set[str]] = {}
        for path, qualified in definitions.get(symbol, ()):
            files.setdefault(qualified, set()).add(path)
        widest.append({"symbol": symbol, "modules": count, "definitions": [
            {"qualified": qualified, "paths": sorted(paths)}
            for qualified, paths in sorted(files.items())]})
    return widest


def _reference_fanout_detail(
    selected: Mapping[str, tuple[str, ...]],
    definitions: Mapping[str, set[tuple[str, str]]],
) -> str:
    """Name the five widest changed symbols in whole entries within 500 chars.

    Each entry names the symbol's definitions by qualified name and file,
    such as `Loop.run in agentos/server.py`.
    """
    detail = (f"{len(selected)} registered modules statically match changed symbols; "
              f"inspection cap is {MAX_REFERENCE_CANDIDATES}")
    label = "; widest changed symbols: "
    for item in _widest_symbols(selected, definitions):
        named = " and ".join(f"{row['qualified']} in {', '.join(row['paths'])}"
                             for row in item["definitions"])
        entry = f"{label}{named}: {item['modules']} modules"
        if len(detail) + len(entry) > 500:
            break
        detail += entry
        label = "; "
    return detail


def _commands_cover(module: str, commands: Sequence[Sequence[str]]) -> bool:
    dotted = f"tests.{module}"
    path = f"tests/{module}.py"
    for command in commands:
        values = [str(arg) for arg in command]
        normalized = [value.replace("\\", "/") for value in values]
        runner, runner_args = _command_runner(normalized)
        python = runner.startswith(("python", "pypy"))
        unittest = python and _runs_python_module(runner_args, "unittest")
        pytest = (runner in {"pytest", "py.test"}
                  or python and _runs_python_module(runner_args, "pytest"))
        if unittest and "discover" in values:
            start = (values[values.index("-s") + 1]
                     if "-s" in values and values.index("-s") + 1 < len(values)
                     else "tests")
            pattern = (values[values.index("-p") + 1]
                       if "-p" in values and values.index("-p") + 1 < len(values)
                       else "test*.py")
            if (posixpath.normpath(start) == "tests"
                    and pattern in {f"{module}.py", "test_*.py", "test*.py"}):
                return True
        for value in normalized:
            path_target = value == path or value.startswith(path + "::")
            dotted_target = value == dotted or value.startswith(dotted + ".")
            if ((python or pytest) and path_target
                    or unittest and dotted_target):
                return True
    return False


def _command_runner(values: list[str]) -> tuple[str, list[str]]:
    if not values:
        return "", []
    runner = posixpath.basename(values[0])
    args = values[1:]
    if runner == "uv" and args and args[0] == "run" and len(args) > 1:
        runner = posixpath.basename(args[1])
        args = args[2:]
    return runner, args


def _runs_python_module(args: list[str], module: str) -> bool:
    try:
        index = args.index("-m")
    except ValueError:
        return False
    return (index + 1 < len(args) and args[index + 1] == module
            and all(option.startswith("-") for option in args[:index]))


def _path_allowed(path: str, writable_paths: Sequence[str]) -> bool:
    normalized = posixpath.normpath(path)
    return any(normalized == posixpath.normpath(str(writable))
               or normalized.startswith(
                   posixpath.normpath(str(writable)).rstrip("/") + "/")
               for writable in writable_paths)


def _observation_ok(observation: dict) -> bool:
    return observation.get("exit_code") == 0 and not observation.get("timed_out")


def declared_focus(mapping: dict, path: str):
    """One architecture declaration lookup for mission and release planning."""
    return next((row["focused_test_modules"] for row in mapping["modules"]
                 if row["path"] == path), None)


def disposable_command_proofs(root: Path) -> tuple[str, ...]:
    """Explicit existing CLI proofs; never discover or run arbitrary tools."""
    path = root / GATE_MANIFEST
    if not path.is_file():
        return ()
    return _command_proof_values(json.loads(path.read_text()))


def _command_proof_values(payload: dict) -> tuple[str, ...]:
    values = payload.get("disposable_command_proofs", [])
    if (not isinstance(values, list)
            or any(not isinstance(value, str) or not value.startswith("tools/postgres_")
                   or not value.endswith("_proof.py") or len(value.split("/")) != 2
                   or not PurePosixPath(value).stem.isidentifier() for value in values)
            or len(values) != len(set(values))):
        raise ValueError("invalid disposable_command_proofs registry")
    return tuple(values)


def _candidate_proof_bytes(root: Path, path: str, entry: dict) -> bytes:
    file = root / path
    if (not _tree_blob(entry, "after", path) or entry["after"].get("path") != path
            or file.resolve() != root.resolve() / path or file.is_symlink() or not file.is_file()):
        raise ValueError(f"candidate proof is not a tracked regular file: {path}")
    content = file.read_bytes()
    if hashlib.sha256(content).hexdigest() != entry["after"]["content_sha256"]:
        raise ValueError(f"candidate proof differs from committed candidate: {path}")
    return content


def release_command_proofs(root: Path, entries: Sequence[dict], driver: Sequence[str]):
    """Add only new committed proofs; candidate declarations cannot drop floors."""
    changed = {path: entry for entry in entries
               for path in (entry.get("old_path"), entry.get("new_path")) if path}
    declaration = changed.get(GATE_MANIFEST)
    if declaration is None:
        return set(driver), []
    proposed = set(_command_proof_values(json.loads(
        _candidate_proof_bytes(root, GATE_MANIFEST, declaration))))
    removed = set(driver) - proposed
    if removed:
        raise ValueError("candidate removes deployed command proofs: " + ", ".join(sorted(removed)))
    added = sorted(proposed - set(driver))
    for path in added:
        entry = changed.get(path, {})
        if entry.get("change_kind") != "added":
            raise ValueError(f"candidate command proof was not added: {path}")
        _candidate_proof_bytes(root, path, entry)
    return proposed, added


def native_checks(root: Path, references: dict, path: str) -> set[str]:
    from .release_checks import SUPPORT_CHECKS
    declared = {name for name in SUPPORT_CHECKS.get(path, ()) if name.startswith("tools/")}
    if path.startswith(("agentos/storage/", "agentos/postgres_")):
        proofs = disposable_command_proofs(root)
        declared.update(referenced_checks(references, path) & set(proofs))
        declared.update(proof for proof in proofs if path in proof_reach(str(root), proof))
    return declared


def proof_reach(root: str, proof: str) -> frozenset[str]:
    """Every repository module ``proof`` reaches through module-level imports.

    A proof reaches storage through its case helpers and the product modules
    they import: on 2026-11-03 the cutover proof reached push_registry only
    through agentos/push.py, was not selected, and failed the release.
    Imports inside function bodies are left out; Agent OS imports lazily
    almost everywhere, and following them would select every proof.
    """
    seen, pending = set(), [proof]
    while pending:
        relative = pending.pop()
        if relative not in seen:
            seen.add(relative)
            pending.extend(_module_level_imports(root, relative))
    return frozenset(seen)


@lru_cache(maxsize=4096)
def _module_level_imports(root: str, relative: str, *, strict: bool = False) -> tuple[str, ...]:
    def located(dotted: str) -> str | None:
        base = dotted.replace(".", "/")
        return next((name for name in (base + ".py", base + "/__init__.py")
                     if (Path(root) / name).is_file()), None)
    try:
        tree = ast.parse((Path(root) / relative).read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        if strict:
            raise
        return ()
    package = PurePosixPath(relative).parent.as_posix().replace("/", ".")
    found = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            found.extend(located(alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            parts = package.split(".")[:len(package.split(".")) - node.level + 1] if node.level else []
            module = ".".join(parts + ([node.module] if node.module else []))
            found.append(located(module))
            found.extend(located(f"{module}.{alias.name}") for alias in node.names)
    return tuple(sorted({name for name in found
                         if name and name.split("/")[0] in ("agentos", "tools")}))


def import_selected_proofs(root: Path, changed_paths: Sequence[str], selected: set[str],
                           proofs: Sequence[str]) -> list[str]:
    """Bound direct import coverage, walking only module-level tools helpers.

    The caller supplies the driver's registry. Already selected and absent
    proofs do not contribute to hub fanout or consume the additions cap.
    Strict reads let the caller discard this entire optional step on error.
    """
    changed = {path for path in changed_paths if path.endswith(".py")}
    importers: dict[str, set[str]] = {path: set() for path in changed}
    if not changed:
        return []
    for proof in sorted(set(proofs) - selected):
        if not (root / proof).is_file():
            continue
        seen, pending, reached = set(), [proof], set()
        while pending:
            path = pending.pop()
            if path in seen:
                continue
            seen.add(path)
            imports = _module_level_imports(str(root), path, strict=True)
            reached.update(imports)
            pending.extend(name for name in imports if name.startswith("tools/"))
        for path in changed & reached:
            importers[path].add(proof)
    additions = set().union(*(names for names in importers.values()
                              if len(names) <= PROOF_IMPORT_HUB_LIMIT))
    return sorted(additions)[:MAX_IMPORT_SELECTED_PROOFS]


def candidate_support_checks(root: Path) -> dict[str, tuple[str, ...]]:
    """SUPPORT_CHECKS declared by the candidate's own agentos/release_checks.py.

    Parsed with ast.literal_eval, never executed. The driver's table is
    authoritative; the candidate's entries are consulted only for paths that
    are not protected and not production modules (tool scripts, assets), so a
    change can declare coverage for a tool it touches in the same commit.
    Without this, a change touching an undeclared tool could never deploy:
    the declaration had to be live before the change that needed it (the
    2026-09-12 #925 block).
    """
    try:
        tree = ast.parse((root / "agentos" / "release_checks.py").read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "SUPPORT_CHECKS" for target in node.targets):
            try:
                value = ast.literal_eval(node.value)
            except (ValueError, SyntaxError):
                return {}
            if not isinstance(value, dict):
                return {}
            return {str(key): tuple(str(name) for name in names)
                    for key, names in value.items() if isinstance(names, (list, tuple))}
    return {}


def support_declaration_eligible(path: str) -> bool:
    """Whether a candidate's own SUPPORT_CHECKS entry may cover ``path``.

    Production modules and protected paths take their checks from the
    driver; agentos/ modules declare focused_test_modules in the
    architecture map instead.
    """
    from .release_checks import protected_path
    return not path.startswith("agentos/") and not protected_path(path)


def merged_support_checks(root: Path) -> dict[str, tuple[str, ...]]:
    from .release_checks import SUPPORT_CHECKS
    support = {key: tuple(names) for key, names in SUPPORT_CHECKS.items()}
    for key, names in candidate_support_checks(root).items():
        if key in support or not support_declaration_eligible(key):
            continue
        support[key] = names
    return support


def focused_proof_exemption(root: Path, path: str) -> str | None:
    """Why a changed path needs no focused proof of its own, or None.

    The merge gate selects the lane each reason names; planning readiness
    reads the same answer before asking a plan for a declaration.
    """
    if path.startswith("tests/test_") and path.endswith(".py"):
        return "test_module"
    if path.startswith("docs/runbooks/") and (root / "tests/test_runbooks.py").is_file():
        return "runbook"
    if path.endswith(".md") or (path.startswith(("docs/", "corpus/"))
                                and not path.endswith((".py", ".sh"))):
        return "prose"
    if path.startswith("agentos/web/"):
        return "web_asset"
    return None


def focused_path_checks(root: Path, driver_root: Path, path: str, *, focused, consumers: set[str],
                        support: Mapping[str, Sequence[str]], commands) -> set[str]:
    """The focused checks one changed path names; empty is focused_proof_missing.

    One calculation for the merge gate and planning readiness, so a plan is
    asked for exactly the declaration the gate would otherwise refuse.
    """
    from .release_checks import SAFETY_CHECKS
    checks = set(focused if isinstance(focused, list) else ())
    checks.update(SAFETY_CHECKS.get(path, ()))
    checks.update(support.get(path, ()))
    checks.update(consumers if not path.startswith("tools/") else consumers & set(commands))
    conventional = "test_" + Path(path).stem.replace("-", "_")
    if not checks and not path.startswith(("agentos/", "tools/")) and (driver_root / "tests" / f"{conventional}.py").is_file():
        checks.add(conventional)
    twin = Path(path).stem
    if (not checks and path.startswith("tests/test_") and not path.endswith(".py")
            and twin.isidentifier() and (root / "tests" / f"{twin}.py").is_file()):
        # The same-named test module runs its non-Python twin (PR 1572: test_findability.mjs).
        checks.add(twin)
    if not checks and path.startswith("apps/ios/AgentOSUITests/") and path.endswith(".swift"):
        # PRs 1701 and 1707: a new UI test file had no Python suite naming it.
        checks.update(("test_ios_theme", "test_ios_contract"))
    if path in {"tests/gate_manifest.json", "agentos/architecture_modules.json"}:
        checks.update(("test_architecture_contract", "test_test_impact"))
    if path.startswith("tools/slopcheck_"):
        checks.add("test_structure_ratchet")
    return checks


@dataclass(frozen=True)
class GeneratedDocumentDependency:
    """A document rendered from sources; the first source is its renderer.

    A repository without the renderer does not carry the contract.
    """

    source_paths: tuple[str, ...]
    document_path: str
    regeneration_instruction: str


#: Every file agentos/work_contract_matrix.py reads client evidence from, renderer
#: first; tests/test_docs_consistency.py fails when the matrix reads another.
WORK_BUILD_MATRIX_SOURCES = (
    "agentos/work_contract_matrix.py",
    "agentos/server.py",
    "agentos/mcp.py",
    "agentos/work_cli.py",
    "agentos/web/work-agent-review.js",
    "agentos/web/work-api.js",
    "agentos/web/work-build-explanation.js",
    "agentos/web/work-builds.js",
    "agentos/web/work-comparison.js",
    "agentos/web/work-decision-groups.js",
    "agentos/web/work-delegations.js",
    "agentos/web/work-idea-draft.js",
    "agentos/web/work-library-freshness.js",
    "agentos/web/work-library-organizer.js",
    "agentos/web/work-library-sections.js",
    "agentos/web/work-library-sources.js",
    "agentos/web/work-library.js",
    "agentos/web/work-materials.js",
    "agentos/web/work-notifications.js",
    "agentos/web/work-promotion.js",
    "agentos/web/work-protected-acceptance.js",
    "agentos/web/work-repositories.js",
    "agentos/web/work-review-load.js",
    "agentos/web/work-review-threads.js",
    "agentos/web/work-reviews.js",
    "agentos/web/work-search.js",
    "agentos/web/work-state.js",
    "agentos/web/work-tool-interrupts.js",
    "agentos/web/work-visual-history.js",
    "agentos/web/work.js",
    "apps/ios/AgentOS/API/APIClient.swift",
    "apps/ios/AgentOS/Screens/ConsumerViews.swift",
    "apps/ios/AgentOS/Screens/MissionDetailView.swift",
    "apps/ios/AgentOS/Store/AppStore.swift",
)
GENERATED_DOCUMENT_DEPENDENCIES = (
    GeneratedDocumentDependency(
        ("agentos/rule_registry.py",), "docs/RULES.md",
        "regenerate: python3 -m agentos.rule_registry --write-doc"),
    GeneratedDocumentDependency(
        ("agentos/mcp.py",), "docs/MCP.md", "regenerate: python3 -m agentos.mcp --write-doc"),
    # docs/INVARIANTS.md (with its fail-closed inventory) and docs/FEATURES.md
    # are the preflight's generated copies; one registry names their commands.
    *(GeneratedDocumentDependency((source,), document, f"regenerate: {command}")
      for source, (document, command) in verification_preflight.GENERATED_COPIES.items()),
    GeneratedDocumentDependency(
        WORK_BUILD_MATRIX_SOURCES, "docs/WORK_BUILD_CAPABILITIES.md",
        "regenerate: python3 -m agentos.work_contract_matrix --write"),
)
# Adding a production module moves the module map's inventory pin; its
# source is the renderer, which a foreign repository does not carry.
MODULE_MAP_DEPENDENCY = GeneratedDocumentDependency(
    ("agentos/architecture_contract.py",), MODULE_MAP_PATH, MODULE_MAP_REGENERATION)


def generated_document_dependencies(paths: Sequence[str], added: Sequence[str] = ()
                                    ) -> tuple[GeneratedDocumentDependency, ...]:
    """Generated documents required by the sources a change may write.

    Planning and rendered-content contracts use this same dependency decision;
    the contracts still compare the real document with their own renderer.
    Directory access uses the repository's normal writable-path semantics.
    ``added`` names files the change creates; a new agentos module needs
    the module map.
    """
    from .static_facts import covers
    found = tuple(dependency for dependency in GENERATED_DOCUMENT_DEPENDENCIES
                  if any(covers(path, source) for path in paths
                         for source in dependency.source_paths))
    if any(path.startswith("agentos/") and path.endswith(".py") for path in added):
        found += (MODULE_MAP_DEPENDENCY,)
    return found


@dataclass(frozen=True)
class TestCitationRegistry:
    """A registry whose entries cite tests; its own check resolves each citation.

    ``fields`` of each ``constructor`` call in ``declaration`` hold
    ``tests/x.py::Class.test_y`` citations, or bare test module names when
    ``modules`` is set. The source is parsed as data, never imported.
    """

    source_path: str
    declaration: str
    constructor: str
    fields: tuple[str, ...]
    test_module: str
    modules: bool = False


TEST_CITATION_REGISTRIES = (
    TestCitationRegistry("agentos/rule_registry.py", "RULES", "Rule",
                         ("tests", "false_positive_tests"), "test_rule_registry"),
    TestCitationRegistry("agentos/invariants.py", "INVARIANTS", "Invariant",
                         ("positive_tests", "negative_tests"), "test_invariants"),
    TestCitationRegistry("agentos/feature_registry.py", "FEATURES", "Feature",
                         ("tests",), "test_feature_registry", modules=True),
)
#: The planning repair that grants a citing registry (spec_gate).
TEST_CITATION_REPAIR = "test_citation_registry"
_CITED_TEST = re.compile(r"(tests/[\w/]+\.py)::(\w+\.test_\w+)")
_CITED_MODULE = re.compile(r"test_\w+")


def registry_test_citations(registry: TestCitationRegistry, source: str | bytes,
                            ) -> frozenset[tuple[str, str | None]]:
    """(test file, Class.test_name) identities one registry source cites.

    A module citation is (file, None): it names every test in the file.
    String constants in the declared fields count; nothing is evaluated.
    """
    found: set[tuple[str, str | None]] = set()
    for node in ast.parse(source).body:
        targets = (node.targets if isinstance(node, ast.Assign)
                   else [node.target] if isinstance(node, ast.AnnAssign) else [])
        if not targets or node.value is None or not any(
                isinstance(target, ast.Name) and target.id == registry.declaration for target in targets):
            continue
        for call in ast.walk(node.value):
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                    and call.func.id == registry.constructor):
                continue
            for keyword in call.keywords:
                if keyword.arg not in registry.fields:
                    continue
                for item in ast.walk(keyword.value):
                    if not (isinstance(item, ast.Constant) and isinstance(item.value, str)):
                        continue
                    if registry.modules and _CITED_MODULE.fullmatch(item.value):
                        found.add((f"tests/{item.value}.py", None))
                    elif not registry.modules and (match := _CITED_TEST.fullmatch(item.value)):
                        found.add((match[1], match[2]))
    return frozenset(found)


def citing_registries(
    citations: Mapping[TestCitationRegistry, Iterable[tuple[str, str | None]]],
    changed: Iterable[tuple[str, str | None]],
) -> dict[TestCitationRegistry, set[str]]:
    """Registries citing a changed test, with the cited test files.

    The one citation decision for verification, release impact and planning.
    Identities are qualified by file: a same-named test in another file is a
    different test. A changed (path, None) stands for every test in the files
    ``path`` covers, which is how planning scopes files before any candidate
    exists; a cited (path, None) is a whole module, so any test in it counts.
    """
    from .static_facts import covers
    changed = tuple(changed)
    found: dict[TestCitationRegistry, set[str]] = {}
    for registry, cited in citations.items():
        for path, test in cited:
            if any((covers(scope, path) and None in (test, name)) or (scope, name) == (path, test)
                   for scope, name in changed):
                found.setdefault(registry, set()).add(path)
    return found


def _test_definitions(source: str | bytes) -> dict[str, str]:
    """Each Class.test_name a test file defines, with its definition's dump.

    Registries resolve citations by attribute lookup, so a test inherited
    from a class in the same file counts for the subclass too.
    """
    classes = {node.name: node for node in ast.parse(source).body if isinstance(node, ast.ClassDef)}

    def methods(name: str, seen: frozenset[str]) -> dict[str, str]:
        node = classes.get(name)
        if node is None or name in seen:
            return {}
        found: dict[str, str] = {}
        for base in reversed(node.bases):
            if isinstance(base, ast.Name):
                found.update(methods(base.id, seen | {name}))
        found.update((item.name, ast.dump(item)) for item in node.body
                     if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and item.name.startswith("test_"))
        return found

    return {f"{name}.{test}": dump for name in classes
            for test, dump in methods(name, frozenset()).items()}


def _present_blobs(root: Path, revision: str, paths: Sequence[str]) -> set[str]:
    listed = decode_text(_git(root, ["ls-tree", "-z", "--name-only", revision, "--", *paths]),
                         operation="test_impact.ls_tree", stage=_STAGE)
    return set(listed.split("\0")) - {""}


def changed_test_identities(
    root: Path, base: str, head: str, entries: Sequence[dict], files: set[str] | None = None,
) -> set[tuple[str, str | None]]:
    """(test file, Class.test_name) identities a change adds, alters or removes.

    Base and candidate files are parsed from their committed trees, never
    imported. A rename moves every test to a new identity. A file present on
    one side only, or renamed, also yields (file, None) for that side: every
    test it held. ``files`` limits which test files are read.
    """
    changed: set[tuple[str, str | None]] = set()
    for entry in entries:
        sides = []
        for revision, key in ((base, "old_path"), (head, "new_path")):
            path = str(entry.get(key) or "")
            wanted = (path.startswith("tests/") and path.endswith(".py")
                      and (files is None or path in files))
            sides.append((path, revision if wanted else None))
        if not any(revision for _, revision in sides):
            continue
        definitions = []
        for path, revision in sides:
            present = revision is not None and path in _present_blobs(root, revision, [path])
            definitions.append({(path, name): dump for name, dump in
                                _test_definitions(_show(root, revision, path)).items()}
                               if present else None)
        before, after = definitions
        old, new = before or {}, after or {}
        changed.update(key for key in old.keys() | new.keys() if old.get(key) != new.get(key))
        if before is None or after is None or sides[0][0] != sides[1][0]:
            changed.update((path, None) for (path, _), side in zip(sides, definitions)
                           if side is not None)
    return changed


def citation_registry_checks(
    root: Path, base: str, head: str, entries: Sequence[dict],
) -> dict[str, set[str]]:
    """Registry check modules a change's cited tests select, with the cited files.

    Citations are read from the base and candidate registries alike, so a
    candidate that drops a citation along with its test still selects the
    check the base registry obligates; a test present only at the base is
    read from the base tree. A change touching no test file, or a checkout
    carrying none of the registries (a foreign repository), reads nothing.
    """
    sources = [registry.source_path for registry in TEST_CITATION_REGISTRIES]
    if not any(str(entry.get(key) or "").startswith("tests/") for entry in entries
               for key in ("old_path", "new_path")) or not any(
                   (root / source).is_file() for source in sources):
        return {}
    citations: dict[TestCitationRegistry, set[tuple[str, str | None]]] = {}
    for revision in dict.fromkeys((base, head)):
        present = _present_blobs(root, revision, sources)
        for registry in TEST_CITATION_REGISTRIES:
            if registry.source_path in present:
                citations.setdefault(registry, set()).update(registry_test_citations(
                    registry, _show(root, revision, registry.source_path)))
    files = {path for cited in citations.values() for path, _ in cited}
    if not files:
        return {}
    changed = changed_test_identities(root, base, head, entries, files)
    found: dict[str, set[str]] = {}
    for registry, paths in citing_registries(citations, changed).items():
        found.setdefault(registry.test_module, set()).update(paths)
    return found


#: Registries whose entries name source files as ``path:Symbol`` components.
#: The registry's check proves each component still resolves and still
#: spells the entry's codes, so a change to a named file selects it
#: (2026-11-20: a service.py edit dropped an INV-007 code unselected).
COMPONENT_REGISTRIES = (("agentos/invariants.py", "INVARIANTS", "components", "test_invariants"),)


def registry_component_paths(source: str | bytes, declaration: str, field: str) -> frozenset[str]:
    """Files named by ``field`` keyword strings in the ``declaration`` assignment."""
    found: set[str] = set()
    for node in ast.parse(source).body:
        targets = (node.targets if isinstance(node, ast.Assign)
                   else [node.target] if isinstance(node, ast.AnnAssign) else [])
        if not targets or node.value is None or not any(
                isinstance(target, ast.Name) and target.id == declaration for target in targets):
            continue
        for keyword in ast.walk(node.value):
            if isinstance(keyword, ast.keyword) and keyword.arg == field:
                found.update(constant.value.partition(":")[0] for constant in ast.walk(keyword.value)
                             if isinstance(constant, ast.Constant) and isinstance(constant.value, str))
    return frozenset(found)


def component_registry_checks(
    root: Path, base: str, head: str, entries: Sequence[dict],
) -> dict[str, set[str]]:
    """Registry checks a change selects by touching a file the registry names.

    The registry is read from the candidate checkout. A change that edits the
    registry itself already selects its check through SUPPORT_CHECKS.
    """
    changed = {str(entry[key]) for entry in entries for key in ("old_path", "new_path") if entry.get(key)}
    found: dict[str, set[str]] = {}
    for source, declaration, field, module in COMPONENT_REGISTRIES:
        if not changed or not (root / source).is_file():
            continue
        named = changed & registry_component_paths((root / source).read_bytes(), declaration, field)
        if named:
            found.setdefault(module, set()).update(named)
    return found


def planning_citation_registries(root: Path, paths: Sequence[str]
                                 ) -> dict[TestCitationRegistry, set[str]]:
    """Registries citing a test in a file the plan may write, with those files.

    No candidate exists at planning, so any test in a writable test file may
    be renamed or removed; each registry is read from the observed tree.
    """
    scoped = [(path, None) for path in paths if path]
    citations = {registry: registry_test_citations(
                     registry, (root / registry.source_path).read_bytes())
                 for registry in TEST_CITATION_REGISTRIES
                 if (root / registry.source_path).is_file()}
    return citing_registries(citations, scoped)


def added_file_obligations(root: Path, paths: Sequence[str]) -> dict:
    """Declaration repairs shared by planning and candidate gate validation.

    Test modules need exactly one canonical lane, rather than SUPPORT_CHECKS.
    Missing registries keep foreign repositories' existing behavior; malformed
    manifests and duplicate membership cannot establish a valid registration.
    """
    from .static_facts import gate_registered_modules
    tests = sorted({PurePosixPath(path).stem for path in paths
                    if path.startswith("tests/test_") and path.endswith(".py")})
    registered = gate_registered_modules(str(root)) if tests else None
    manifest = root / GATE_MANIFEST
    if tests and manifest.exists():
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        lanes = payload.get("canonical_lanes") if isinstance(payload, dict) else None
        if not isinstance(lanes, list) or not lanes or any(
                not isinstance(lane, list) or any(not isinstance(name, str) or not name
                                                 for name in lane) for lane in lanes):
            raise ValueError(f"{GATE_MANIFEST}: canonical_lanes must contain lists of module names")
        names = [name for lane in lanes for name in lane]
        if not names:
            raise ValueError(f"{GATE_MANIFEST}: canonical_lanes has no registered modules")
        registered = frozenset(_validated_manifest_modules(names, "canonical_lanes"))
    return {
        "support_declarations": undeclared_added_paths(root, paths),
        "lane_registrations": [name for name in tests if registered is not None and name not in registered],
        "registered": registered,
    }


def undeclared_added_paths(root: Path, paths: Sequence[str]) -> list[str]:
    """Paths a plan adds that the merge gate would name focused_proof_missing.

    Readiness observes one repository as both candidate and driver: its
    tests, architecture map, command proofs and SUPPORT_CHECKS, the
    candidate's read with ast and never executed. Only paths a SUPPORT_CHECKS
    entry may cover are named; agentos/ modules keep their architecture
    declaration and its readiness handling. A tests/ file is also covered by
    the candidate tests that name it, which a plan has not written yet, so
    the gate alone decides it.
    """
    eligible = [path for path in dict.fromkeys(paths) if support_declaration_eligible(path)
                and not path.startswith("tests/") and focused_proof_exemption(root, path) is None]
    if not eligible:
        return []
    registry = root / "agentos" / "architecture_modules.json"
    mapping = json.loads(registry.read_text(encoding="utf-8")) if registry.is_file() else {"modules": []}
    support = merged_support_checks(root)
    commands = set(disposable_command_proofs(root))

    def uncovered(candidates: list[str], references: dict) -> list[str]:
        missing = []
        for path in candidates:
            focused = declared_focus(mapping, path)
            if isinstance(focused, dict):
                continue  # An unknown architecture declaration is not a support entry's to fill.
            consumers = file_obligations(root, references, path, support=support)
            if path in commands:
                consumers.add(path)
            if not focused_path_checks(root, root, path, focused=focused, consumers=consumers,
                                       support=support, commands=commands):
                missing.append(path)
        return missing

    missing = uncovered(eligible, {})
    # Parsing every test takes seconds. A test names an added file only where
    # its text holds the path, or for a module the dotted name or a
    # ``from package import`` naming it; without one, nothing consumes the file.
    sources = sorted(source for source in [*(root / "tests").glob("*.py"), *(root / name for name in commands)]
                     if source.is_file())
    texts = [source.read_text(encoding="utf-8", errors="replace") for source in sources]

    def named(path: str, text: str) -> bool:
        if not path.endswith(".py"):
            return path in text
        module = PurePosixPath(path)
        package, stem = re.escape(module.parent.as_posix().replace("/", ".")), re.escape(module.stem)
        if module.parent.as_posix() == ".":
            return re.search(rf"\b{stem}\b", text) is not None
        return re.search(rf"\b{package}\.{stem}\b|\bfrom\s+{package}\s+import\s+(?:\([^)]*|[^\n]*)\b{stem}\b",
                         text) is not None

    if any(named(path, text) for text in texts for path in missing):
        missing = uncovered(missing, _observed_test_references(root, sources))
    return missing


ADAPTER_PACKAGE = PurePosixPath("agentos/runner")


def checked_adapters(root: Path, module_map: Mapping) -> dict[str, tuple[dict, frozenset[str]]]:
    """Architecture rows that define engine adapters, by dotted module name.

    An adapter is a top-level class with a ``prepare_run`` method in an
    agentos/runner module. Sources are parsed with ast, never executed.
    """
    adapters = {}
    for entry in module_map["modules"]:
        path = PurePosixPath(entry["path"])
        if path.parent != ADAPTER_PACKAGE:
            continue
        stat = (root / path).stat()
        classes = _adapter_classes(str(root / path), stat.st_mtime_ns, stat.st_size)
        if classes:
            adapters[".".join(path.with_suffix("").parts)] = (entry, classes)
    return adapters


@lru_cache(maxsize=256)
def _adapter_classes(file: str, _mtime_ns: int, _size: int) -> frozenset[str]:
    """One parse per file version; readiness repeats it for every plan."""
    tree = ast.parse(Path(file).read_text(encoding="utf-8"))
    return frozenset(node.name for node in tree.body
                     if isinstance(node, ast.ClassDef) and any(
                         isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))
                         and method.name == "prepare_run" for method in node.body))


@lru_cache(maxsize=1024)
def _imported_names(file: str, _mtime_ns: int, _size: int) -> tuple[tuple[str | None, frozenset[str]], ...]:
    """Every ``from module import names`` anywhere in one file version."""
    tree = ast.parse(Path(file).read_text(encoding="utf-8"))
    return tuple((node.module, frozenset(alias.name for alias in node.names))
                 for node in ast.walk(tree) if isinstance(node, ast.ImportFrom))


def undeclared_adapter_consumers(root: Path, manifest: Mapping, module_map: Mapping, *,
                                 tests: Sequence[str] | None = None,
                                 intended: Mapping[str, Sequence[str]] | None = None) -> dict[str, list[str]]:
    """Checked adapter consumers each adapter row does not declare.

    The one consumer decision for the architecture contract and planning
    readiness. A checked consumer is a canonical test module importing an
    adapter class (anywhere in the module, read with ast and never executed);
    its adapter row must name it in focused_test_modules, and an unknown
    declaration names none. ``tests`` limits which canonical modules are
    read (default: all). ``intended`` adds relationships a plan describes
    before its import exists, as {adapter path: test modules}; only
    canonical modules among them count.
    """
    adapters = checked_adapters(root, module_map)
    canonical = {name for lane in manifest["canonical_lanes"] for name in lane}
    consumers = {entry["path"]: set() for entry, _ in adapters.values()}
    for name in sorted(canonical if tests is None else canonical & set(tests)):
        stat = (root / "tests" / f"{name}.py").stat()
        for module, names in _imported_names(str(root / "tests" / f"{name}.py"),
                                             stat.st_mtime_ns, stat.st_size):
            if module in adapters:
                entry, classes = adapters[module]
                if classes & names:
                    consumers[entry["path"]].add(name)
    for path, names in (intended or {}).items():
        if path in consumers:
            consumers[path].update(canonical & set(names))
    missing = {}
    for entry, _ in adapters.values():
        focused = entry["focused_test_modules"]
        declared = set(focused) if isinstance(focused, list) else set()
        absent = consumers[entry["path"]] - declared
        if absent:
            missing[entry["path"]] = sorted(absent)
    return dict(sorted(missing.items()))


_OBSERVED_REFERENCES: dict[str, tuple[tuple, dict[str, set[str]]]] = {}


def _observed_test_references(root: Path, sources: Sequence[Path]) -> dict[str, set[str]]:
    """test_references for readiness, reused while no test or proof file changes."""
    signature = tuple((str(source), source.stat().st_mtime_ns, source.stat().st_size) for source in sources)
    cached = _OBSERVED_REFERENCES.get(str(root))
    if cached is None or cached[0] != signature:
        _OBSERVED_REFERENCES.clear()  # One repository at a time; a plan observes one.
        cached = _OBSERVED_REFERENCES[str(root)] = (signature, test_references(root))
    return cached[1]


def file_obligations(root: Path, references: dict, path: str, *, exports=None, support=None) -> set[str]:
    """Use explicit artifact contracts before expanding fixture consumers."""
    from .release_checks import SUPPORT_CHECKS
    support = SUPPORT_CHECKS if support is None else support
    if path.startswith("agentos/") and not path.startswith("agentos/web/"):
        return native_checks(root, references, path) | path_readers(references, path)
    if path in support:
        return set(support[path])
    return referenced_checks(references, path, exports=exports)


def test_references(root: Path) -> dict[str, set[str]]:
    references = {}
    for file in [*(root / "tests").glob("*.py"),
                 *(root / path for path in disposable_command_proofs(root))]:
        name = str(file.relative_to(root)) if file.parent.name == "tools" else file.stem
        references[name] = _file_references(file)
    return references


def candidate_test_references(root: Path, entries) -> dict[str, set[str]]:
    """References of the test modules a change adds or edits, read from the candidate.

    A new fixture's only consumer can be a test the same change adds, which the
    driver's tests cannot name yet (PR 1564 parked 2026-11-07). These tests run
    in the gate that reads them, so they add coverage and never remove any.
    """
    paths = sorted({str(entry.get("new_path") or "") for entry in entries})
    return {Path(path).stem: _file_references(root / path) for path in paths
            if path.startswith("tests/test_") and path.endswith(".py") and (root / path).is_file()}


# Parsed references by file content. Every plan reads every test file, so an
# unchanged file is parsed once per process (test_test_impact spent 37 minutes
# on the check cell re-parsing the same files, 2026-11-17).
_FILE_REFERENCES: dict[bytes, frozenset[str]] = {}
_FILE_REFERENCES_LIMIT = 4096


def _file_references(file: Path) -> set[str]:
    source = file.read_bytes()
    key = hashlib.sha256(source).digest()
    cached = _FILE_REFERENCES.get(key)
    if cached is None:
        if len(_FILE_REFERENCES) >= _FILE_REFERENCES_LIMIT:
            _FILE_REFERENCES.clear()
        cached = _FILE_REFERENCES[key] = frozenset(_source_references(source))
    return set(cached)


def path_readers(references: Mapping[str, set[str]], path: str) -> set[str]:
    """Test modules and proofs naming ``path`` exactly, as one string or a ``/`` chain.

    tests/test_transitions.py reads ROOT / "agentos" / "service.py" and was
    not selected when service.py changed (2026-11-23).
    """
    return {name for name, values in references.items()
            if name.startswith(("test_", "tools/")) and path in values}


def _joined_path(node: ast.BinOp) -> str | None:
    """``base / "a" / "b.py"`` as ``a/b.py`` for an agentos/ file outside agentos/web/.

    Only that prefix is recorded: other paths keep their substring matching
    in referenced_checks unchanged.
    """
    parts = []
    while isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        if not (isinstance(node.right, ast.Constant) and isinstance(node.right.value, str)):
            return None
        parts.insert(0, node.right.value)
        node = node.left
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        parts.insert(0, node.value)
    joined = "/".join(part.strip("/") for part in parts)
    if len(parts) < 2 or not joined.startswith("agentos/") or joined.startswith("agentos/web/"):
        return None
    return joined


def _source_references(source: bytes) -> set[str]:
    values = set()
    tree = ast.parse(source)
    chained = {id(node.left) for node in ast.walk(tree)
               if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div)}
    for node in ast.walk(tree):
        if (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div)
                and id(node) not in chained):
            joined = _joined_path(node)
            if joined:
                values.add(joined)
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            values.add(node.value)
        elif isinstance(node, ast.Import):
            values.update("import:" + alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            values.update(f"import:{node.module}.{alias.name}" for alias in node.names)
            if any(alias.name == "*" for alias in node.names):
                values.add("import:" + (node.module or ""))
    return values


def changed_test_exports(root: Path, base: str, head: str, entry: dict):
    """Changed top-level bindings, so editing a test does not change its fixture."""
    before, after = [], []
    for commit, side, key, output in ((base, "before", "old_path", before),
                                      (head, "after", "new_path", after)):
        path = str(entry.get(key) or "")
        if not path.endswith(".py") or not _tree_blob(entry, side, path):
            return None  # deletion, addition or incomplete inspection stays conservative
        output.extend(ast.parse(_show(root, commit, path)).body)
    def bindings(nodes):
        named, effects, dependencies = {}, [], {}
        for node in nodes:
            names = []
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names = [node.name]
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if all(isinstance(target, ast.Name) for target in targets):
                    names = [target.id for target in targets]
                else:
                    effects.append(ast.dump(node))
            elif not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
                      and isinstance(node.value.value, str)):
                effects.append(ast.dump(node))
            for name in names:
                named[name] = ast.dump(node)
                dependencies[name] = {item.id for item in ast.walk(node)
                                      if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Load)}
        return named, effects, dependencies
    old, old_effects, old_dependencies = bindings(before)
    new, new_effects, new_dependencies = bindings(after)
    if old_effects != new_effects:
        return None
    changed = {name for name in old.keys() | new.keys() if old.get(name) != new.get(name)}
    dependencies = {name: old_dependencies.get(name, set()) | new_dependencies.get(name, set())
                    for name in old.keys() | new.keys()}
    if changed and any(values & {"globals", "locals", "eval", "exec"} for values in dependencies.values()):
        return None  # Dynamic lookup prevents proving a helper independent.
    while True:
        affected = {name for name, values in dependencies.items() if values & changed}
        if affected <= changed:
            return changed
        changed.update(affected)


def referenced_checks(references: dict[str, set[str]], path: str, *, exports=None) -> set[str]:
    """Find tests consuming a tool, fixture, asset or instruction passage.

    Follow test-helper imports transitively. Read the trusted driver's tests,
    so deleting a candidate import cannot erase an existing obligation.
    """
    python = path.endswith(".py")
    wanted = ({"import:" + path[:-3].replace("/", ".")} if python else {path})
    if python and path.startswith("tests/"):
        wanted.add("import:" + Path(path).stem)
        if not Path(path).name.startswith("test_"):
            # A fixture a test runs as a script is named, not imported (PR 1564).
            wanted.add(Path(path).name)
    exact_modules = set()
    if exports is not None:
        if not exports:
            return set()
        exact_modules = set(wanted)
        wanted.update(token + "." + name for token in exact_modules for name in exports)
    if not python and path.startswith(("tests/", "agentos/web/")):
        wanted.add(Path(path).name)
    selected = set()
    while True:
        found = set()
        for name, values in references.items():
            if name in selected:
                continue
            if any((reference == token or (token not in exact_modules and reference.startswith(token + ".")))
                   if token.startswith("import:") else token in reference
                   for token in wanted for reference in values):
                found.add(name)
        if not found:
            return {name for name in selected if name.startswith(("test_", "tools/"))}
        selected.update(found)
        wanted.update("import:" + name[:-3].replace("/", ".") for name in found if name.startswith("tools/"))
        wanted.update(f"import:tests.{name}" for name in found)
        wanted.update(f"import:{name}" for name in found)


def test_module_importers(root: Path, paths: Sequence[str]) -> dict[str, str]:
    """Test modules that import a test module in ``paths`` -> the imported path.

    Planning has no candidate, so any name in a test file the plan may write
    can change. A Build removed a class from tests/test_auto_merge.py that
    tests/test_graph_projection.py imported; only the merge gate saw the
    ImportError (2026-11-19). Covers ``from tests.X import ...``, ``from
    tests import X`` and ``import tests.X``. Direct importers only: a broken
    importer fails its own run. An unreadable test file selects nothing.
    """
    changed = sorted({PurePosixPath(path).stem for path in paths
                      if path.startswith("tests/test_") and path.endswith(".py")})
    if not changed:
        return {}
    mentioned = re.compile(r"\b(?:" + "|".join(map(re.escape, changed)) + r")\b")
    importers: dict[str, str] = {}
    for source in sorted((root / "tests").glob("test_*.py")):
        try:
            if not mentioned.search(source.read_text(encoding="utf-8", errors="replace")):
                continue
            values = _file_references(source)
        except (OSError, SyntaxError, ValueError):
            continue
        for module in changed:
            tokens = (f"import:tests.{module}", f"import:{module}")
            if module != source.stem and any(
                    value == token or value.startswith(token + ".")
                    for token in tokens for value in values):
                importers[source.stem] = f"tests/{module}.py"
                break
    return importers


#: Lanes every release candidate runs whatever it touched. Each checks a
#: repository-wide invariant a change anywhere can break: structure ceilings,
#: the architecture map, the mission-get census, and route documentation. A
#: merged change that broke two of them left every later landing red until
#: repaired by hand (2026-10-27, 5bea1ed0: census and an undocumented route).
#: test_effect_gateway and test_sql_cost_patterns scan every agentos module,
#: so no import links them to a new or changed one: on 2026-11-27 36ea5321
#: (an untyped main push) and 50749837 (a JSON-to-id comparison) each left
#: main red, and only the nightly full gate saw it. Together they take ~6 s.
RELEASE_WIDE_MODULES = ("test_structure_ratchet", "test_architecture_contract",
                        "test_mission_contract", "test_docs_consistency",
                        "test_effect_gateway", "test_sql_cost_patterns")
IOS_CONTRACT_PROOF = "tests/test_ios_contract.py"


def direct_import_checks(references: Mapping[str, set[str]],
                         changed_paths: Sequence[str]) -> tuple[set[str], dict[str, dict]]:
    """Bound direct test importers per changed module using driver references.

    Count every importer, including checks already selected by other contracts.
    Above MAX_DIRECT_IMPORTERS, select the first MAX_OVERFLOW_IMPORTERS by name
    and record the count and omitted names. Test helpers and command proofs
    never expand this closure. Declared source readers remain required even
    when a module exceeds the import bound.
    """
    from .rule_registry import CHECK_SOURCES, CHECK_SOURCE_READERS

    additions, overflow = set(), {}
    for path in sorted(set(changed_paths)):
        if path in CHECK_SOURCES:
            additions.update(CHECK_SOURCE_READERS)
        if not path.startswith("agentos/") or not path.endswith(".py"):
            continue
        token = "import:" + path[:-3].replace("/", ".")
        importers = {name for name, values in references.items()
                     if name.startswith("test_") and name.isidentifier()
                     and any(value == token or value.startswith(token + ".")
                             for value in values)}
        if len(importers) > MAX_DIRECT_IMPORTERS:
            ordered = sorted(importers)
            additions.update(ordered[:MAX_OVERFLOW_IMPORTERS])
            overflow[path] = {"importers": len(ordered), "omitted": ordered[MAX_OVERFLOW_IMPORTERS:]}
        else:
            additions.update(importers)
    return additions, overflow


def _with_change_requirements(root: Path, manifest, scope: dict) -> dict:
    """Attach advisory observations without changing proof selection or verdict."""
    try:
        from .change_requirements import observe
        advisory = observe(root, manifest)
        if not isinstance(advisory, dict):
            raise TypeError("change requirements observation must be an object")
        json.dumps(advisory, sort_keys=True, allow_nan=False)  # Keep --plan valid JSON.
    except Exception as exc:
        advisory = {
            "schema": "agentos.change-requirements.v1", "mode": "observation", "scope": "partial",
            "advisory_only": True, "status": "unavailable", "complete": False,
            "proof_status": "not_run",
            "scope_note": "Partial advisory unavailable; existing proof selection remains authoritative.",
            "binding": {"base_commit": getattr(manifest, "base_commit", None),
                        "head_commit": getattr(manifest, "head_commit", None),
                        "manifest_digest": getattr(manifest, "digest", None)},
            "traversal": "one_hop", "requirements": [], "records": [],
            "diagnostics": [{"code": "change_requirements.unavailable",
                             "path": "agentos/change_requirements.py",
                             "detail": f"{type(exc).__name__}: {exc}"[:800],
                             "remedy": "Inspect the advisory source; existing proof selection is unchanged."}],
        }
    return {**scope, "change_requirements": advisory}


def plan_release_impact(root: Path, base: str, candidate: str) -> dict:
    """Use declared focused suites; name any path without executable proof."""
    from .release_checks import DRIVER_ROOT, SUPPORT_CHECKS, protected_path
    try:
        manifest = generate_manifest(root, base, candidate)
        added = [str(entry.get("new_path") or "") for entry in manifest.entries
                 if entry.get("change_kind") == "added"
                 and str(entry.get("new_path") or "").startswith("tests/test_")]
        obligations = added_file_obligations(root, added)
        if obligations["lane_registrations"]:
            return _with_change_requirements(root, manifest, {
                "kind": "blocked", "reason": "test_lane_registration",
                "missing": obligations["lane_registrations"],
                "remedy": f"Register each new test module exactly once in an existing {GATE_MANIFEST} canonical_lanes lane."})
        mapping = load_architecture_module_map(root)
        trusted = load_architecture_module_map(DRIVER_ROOT)
        modules = set(RELEASE_WIDE_MODULES)
        missing = []
        candidate_declared = []
        commands, declared_commands = release_command_proofs(
            root, manifest.entries, disposable_command_proofs(DRIVER_ROOT))
        references = test_references(DRIVER_ROOT)
        own_tests = candidate_test_references(root, manifest.entries)
        support = merged_support_checks(root)
        changed_paths: set[str] = set()
        hermetic: frozenset[str] | None = None
        deleted_tests = {Path(str(entry.get("old_path") or "")).stem for entry in manifest.entries
                         if entry.get("change_kind") == "deleted"
                         and str(entry.get("old_path") or "").startswith("tests/test_")}
        for entry in manifest.entries:
            paths = {str(entry.get(key) or "") for key in ("old_path", "new_path")}
            changed_paths.update(paths - {""})
            for path in sorted(paths - {""}):
                exports = changed_test_exports(root, base, candidate, entry) if path.startswith("tests/") else None
                consumers = file_obligations(DRIVER_ROOT, references, path, exports=exports, support=support)
                if path.startswith("tests/") and path not in support and not protected_path(path):
                    consumers |= referenced_checks(own_tests, path, exports=exports)
                if path in commands:
                    consumers.add(path)
                # PR 1716 deleted tools/epoch.py with its only suite and its
                # declaration. Nothing can run a deleted tool; the tests that
                # still name it stay selected as its consumers.
                retired_tool = (path.startswith("tools/") and not protected_path(path)
                                and entry.get("change_kind") == "deleted")
                if retired_tool:
                    consumers -= deleted_tests
                modules.update(consumers)
                exemption = focused_proof_exemption(root, path)
                if exemption == "test_module":
                    if (root / path).is_file():
                        modules.add(Path(path).stem)
                        # The liveness scan reads every test file, so a private polling
                        # loop added to any of them turns it red; changes that never
                        # selected it left main red for a day (2026-10-31..11-01).
                        if (root / "tests/test_test_liveness.py").is_file():
                            modules.add("test_test_liveness")
                        # The hermetic marker scan re-reads every allowlisted
                        # module, so a forbidden marker added to one turns it red.
                        if hermetic is None:
                            try:
                                hermetic = _hermetic_modules(root, candidate)
                            except Exception:
                                hermetic = frozenset()
                        if (Path(path).parent.as_posix() == "tests" and Path(path).stem in hermetic
                                and (root / "tests/test_test_impact.py").is_file()):
                            modules.add("test_test_impact")
                    continue
                if path.startswith(("corpus/", "docs/", ".claude/skills/")) and path.endswith(".md"):
                    # Match corpus._tracked_markdown's roots and suffix. Inspect
                    # both manifest paths so deleted/renamed sources still count.
                    modules.add("test_corpus")
                if exemption == "runbook":
                    # Runbooks name commands and paths that must exist (2026-11-07).
                    modules.add("test_runbooks")
                if exemption == "web_asset":
                    modules.add("test_work_calibration")
                if exemption:
                    continue
                focused = declared_focus(trusted if protected_path(path) else mapping, path)
                if (focused is None and entry.get("change_kind") == "deleted"
                        and (protected_path(path)
                             or (path.startswith("agentos/") and path.endswith(".py")))):
                    # The candidate inventory cannot retain a deleted module.
                    # Keep its checks from the gate's bound base, never from
                    # candidate declarations. Additions still require trusted coverage.
                    # Unprotected agentos modules too: deleting planning_state.py
                    # with its entry left PR 1896 blocked for good (2026-11-22).
                    historical = json.loads(_show(root, base, "agentos/architecture_modules.json"))
                    prior = declared_focus(historical, path)
                    if isinstance(prior, list) and prior and all(
                            isinstance(name, str) and name.startswith("test_") and name.isidentifier()
                            for name in prior):
                        focused = prior
                if (focused is None and protected_path(path) and path.startswith("agentos/")
                        and path.endswith(".py") and entry.get("change_kind") == "added"):
                    # A protected module added by this candidate cannot be in the
                    # driver's live map: the declaration would have to land before
                    # the module it covers, which parked automatic deploys (#1168).
                    # Accept the candidate's own declaration for a path the driver
                    # map does not know -- never for one it does, so a candidate
                    # can neither replace nor shrink a live declaration -- and name
                    # every acceptance in the verdict's gate scope.
                    proposed = declared_focus(mapping, path)
                    if isinstance(proposed, list) and proposed and all(
                            isinstance(name, str) and name.startswith("test_") and name.isidentifier()
                            for name in proposed):
                        focused = proposed
                        candidate_declared.append(path)
                if isinstance(focused, dict) or (
                        protected_path(path) and path.endswith(".py")
                        and path.startswith("agentos/") and not focused):
                    missing.append(path + ": focused_test_modules is unknown")
                    continue
                checks = focused_path_checks(root, DRIVER_ROOT, path, focused=focused, consumers=consumers,
                                             support=support, commands=commands)
                if retired_tool:
                    checks -= deleted_tests
                    if not checks:
                        continue
                if not checks:
                    missing.append(path)
                modules.update(checks)
        # A cited test changed, renamed or removed selects its registry's
        # check; a registry check deleted with its tests runs nowhere.
        modules.update((set(citation_registry_checks(root, base, candidate, manifest.entries))
                        | set(component_registry_checks(root, base, candidate, manifest.entries)))
                       - deleted_tests)
        # PRs 1581 and 1585 changed the iOS missions and decisions payloads
        # through modules that never selected the iOS contract proof.
        if (root / IOS_CONTRACT_PROOF).is_file() and any(
                changed_paths & proof_reach(str(reach_root), IOS_CONTRACT_PROOF)
                for reach_root in (DRIVER_ROOT, root)):
            modules.add(Path(IOS_CONTRACT_PROOF).stem)
        direct_imports, direct_import_overflow = direct_import_checks(references, sorted(changed_paths))
        modules.update(direct_imports)
        for check in modules:
            check_path = root / check if check in commands else root / "tests" / (check.split(".")[0] + ".py")
            if not check_path.is_file():
                missing.append(f"missing check: {check}")
        if missing:
            return _with_change_requirements(root, manifest, {
                "kind": "blocked", "reason": "focused_proof_missing", "missing": sorted(set(missing)),
                "remedy": "Declare focused_test_modules for production modules, or a matching test/explicit release check for tools; no full-suite fallback."})
        try:
            import_selected = import_selected_proofs(
                root, sorted(changed_paths), modules, disposable_command_proofs(DRIVER_ROOT))
        except Exception:
            import_selected = []
        modules.update(import_selected)
        scope = {"kind": "focused", "reason": "declared_behavior_checks", "paths": sorted(changed_paths),
                 "base_commit": base, "manifest_digest": manifest.digest,
                 "modules": sorted(modules), "direct_import_overflow": direct_import_overflow}
        if import_selected:
            scope["import_selected_proofs"] = import_selected
        if candidate_declared:
            scope["candidate_declared_protected_modules"] = sorted(candidate_declared)
        if declared_commands:
            scope["candidate_declared_disposable_command_proofs"] = declared_commands
        return _with_change_requirements(root, manifest, scope)
    except Exception as exc:
        return {"kind": "blocked", "reason": "impact_classification_unavailable",
                "detail": f"{type(exc).__name__}: {exc}",
                "remedy": "Repair the named inspection failure; required proof is incomplete."}
