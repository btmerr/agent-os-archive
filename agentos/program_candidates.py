"""Private per-child Program candidates: a dependent child starts on its dependencies' work (roadmap E12).

agentos/program_admission.py lets a Program child launch once its
dependencies end, but the child would still start on the bare approved base
and never see the code it depends on. ``launch_candidate`` is called by the
launch path (agentos/storage/service_launch.py) after the admission gate.
A mission no current Program revision proposes, and a child without
dependencies, keep their approved base and get no manifest. For a dependent
child, every transitive dependency's latest delivered head
(``program_admission.mission_history``) is merged, in the contract's
``integration_order``, onto the approved base in a scratch worktree, as
agentos/gate_reissue.py composes a re-issue start. The result is pinned
under the private ref ``refs/agentos/program/<program>/<child>/<digest>``,
never a branch and never pushed, and identical inputs reuse the pinned
commit. A dependency without a delivered head refuses with
``program_candidate.missing_head:<mission_id>``; a textual merge conflict
with ``program_candidate.textual_conflicts:<paths>``. A refusal is the
child's queue reason, so it waits and the next tick tries again.

``combined_candidate`` composes one revision's whole Program: every
child's latest delivered head is merged, in ``integration_order``, onto
``base`` the same way, each head is checked to be an ancestor of the result
and every changed path to lie within ``owner_authority.writable_paths``
(``program_continuity.path_within``), and only then is the result pinned
under ``refs/agentos/program-combined/<program>/<digest>``. Its manifest
names the revision, base, child heads, changed paths, ref, digest and
commit. A refusal names ``program_combined.missing_head:<mission_id>``,
``program_combined.textual_conflicts:<paths>`` or
``program_combined.authority_overrun:<path>`` and pins nothing.

``settle_program`` gives a current revision one delivered result. The
service's restart-safe sweep calls it for every current revision through
``reconcile_settlements``. Once every child is DRAFT_READY or MERGED, the
combined candidate is composed and each ``final_proof_requirements`` entry,
one verification command in shell words, runs in a detached checkout of
the exact combined commit through agentos/external_candidate.py's contained
runner, and passes only with a qualified receipt. The observations become
one Evidence node bound to the revision, its contract digest, the base,
the exact child heads, the combined commit and the requirements, so a
changed revision, head or requirement never reuses an earlier verdict.
Inside the settlement's write transaction the revision, whether a later
revision supersedes it, every child's delivery state and head, and the
requirements are re-read; on PostgreSQL through that transaction's own
connection, under the commit-order lock it holds until the Receipt
commits. When any input moved since the proof ran, delivery
holds with ``program_settlement.stale_final_proof:<field>``
(``revision_superseded`` or ``child_states`` for those two). A passing,
still-current proof appends one ``program.settlement`` Receipt naming the
combined commit; later passes find it and append nothing. A failed proof
holds with ``program_settlement.failed_final_proof:<requirement>:<reason>``
until its inputs change. ``settlement_view`` reads the same records for
the Program projection and writes nothing.
"""

from __future__ import annotations

import hashlib
import re
import shlex
import tempfile
from pathlib import Path
from types import SimpleNamespace

from .execution_contract import canonical_json_bytes
from .program_admission import _is_revision, current_revisions, mission_history, mission_state
from .program_continuity import path_within
from .program_contract import PROGRAM_REVISION_KIND, ProgramContractError, reload_program_revision

REF_ROOT = "refs/agentos/program"
COMBINED_REF_ROOT = "refs/agentos/program-combined"
_CHILD, _COMBINED, _SETTLE = "program_candidate", "program_combined", "program_settlement"
FINAL_PROOF_KIND, SETTLEMENT_EFFECT = "program.final_proof", "program.settlement"
DELIVERED_STATES = frozenset({"DRAFT_READY", "MERGED"})
_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_AUTHOR = ("-c", "user.name=Agent OS", "-c", "user.email=agentos@local", "-c", "core.hooksPath=/dev/null")


class ProgramCandidateRefused(RuntimeError):
    """The child cannot start on a candidate yet; ``reason`` names why."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def dependency_closure(contract: dict, mission_id: str) -> list[str]:
    """Every transitive dependency of ``mission_id``, in the contract's integration_order."""
    direct = {child["mission_id"]: list(child["dependencies"]) for child in contract["children"]}
    pending, seen = list(direct.get(mission_id, ())), set()
    while pending:
        dependency = pending.pop()
        if dependency not in seen:
            seen.add(dependency)
            pending.extend(direct.get(dependency, ()))
    return [identity for identity in contract["integration_order"] if identity in seen]


def delivered_head(graph, mission_id) -> str | None:
    """The latest delivered head a dependency's Runs or PullRequests record, or None."""
    heads = [row["candidate_head"] for row in mission_history(graph, mission_id) if row.get("candidate_head")]
    return str(heads[-1]) if heads else None


def _plan(graph, mission_id) -> tuple[str, str, list[str]] | None:
    """(revision, program, dependencies) for a dependent child of exactly one current revision."""
    plans = []
    for revision_id in current_revisions(graph, mission_id):
        try:
            contract = reload_program_revision(graph, revision_id).contract.to_dict()
        except ProgramContractError as exc:
            raise ProgramCandidateRefused(f"program_candidate.revision_unverified:{revision_id}") from exc
        dependencies = dependency_closure(contract, mission_id)
        if dependencies:
            plans.append((revision_id, str(contract["program_id"]), dependencies))
    if len(plans) > 1:
        raise ProgramCandidateRefused(
            "program_candidate.ambiguous_revisions:" + ",".join(plan[0] for plan in plans))
    return plans[0] if plans else None


def _ref(manager, root: str, segments: tuple[str, ...], digest: str, prefix: str = _CHILD) -> str:
    named = "/".join(segments)
    if not all(_SEGMENT.fullmatch(segment) for segment in segments):
        raise ProgramCandidateRefused(f"{prefix}.ref_invalid:{named}")
    ref = f"{root}/{named}/{digest}"
    if manager._run_git(manager.repository_root, "check-ref-format", ref).returncode:
        raise ProgramCandidateRefused(f"{prefix}.ref_invalid:{named}")
    return ref


def _pinned(manager, ref: str) -> str | None:
    found = manager._run_git(manager.repository_root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return found.stdout.strip() if found.returncode == 0 else None


def _merge_heads(manager, base: str, heads: list[dict], prefix: str = _CHILD) -> str:
    """Merge each head onto ``base`` in order inside a scratch worktree; return the result."""
    from .runner.worktrees import WorktreeError
    with tempfile.TemporaryDirectory(prefix="agentos-program-candidate-") as parent:
        scratch = Path(parent) / "worktree"
        try:
            manager._git(manager.repository_root, "worktree", "add", "--detach", str(scratch), base)
            for row in heads:
                merged = manager._run_git(scratch, *_AUTHOR, "merge", "--no-ff", "--no-verify", "--no-edit", "-m",
                                          f"Program candidate: merge delivered head of {row['mission_id']}",
                                          row["head"])
                unmerged = manager._git(scratch, "diff", "--name-only", "-z", "--diff-filter=U")
                paths = sorted(filter(None, unmerged.split("\0")))
                if paths:
                    raise ProgramCandidateRefused(f"{prefix}.textual_conflicts:" + ",".join(paths))
                if merged.returncode:
                    raise WorktreeError(f"{prefix}.compose_failed", merged.stderr)
            return manager._git(scratch, "rev-parse", "HEAD")
        finally:
            if scratch.exists():
                manager._git(manager.repository_root, "worktree", "remove", "--force", str(scratch))


def _check_inputs(manager, base: str, heads: list[dict], prefix: str) -> None:
    """Refuse a malformed base, or a head this repository does not hold as a commit."""
    if not _COMMIT.fullmatch(str(base)):
        raise ProgramCandidateRefused(f"{prefix}.base_invalid:{base}")
    for row in heads:
        head = str(row["head"])
        if (not _COMMIT.fullmatch(head) or manager._run_git(
                manager.repository_root, "cat-file", "-e", f"{head}^{{commit}}").returncode):
            raise ProgramCandidateRefused(f"{prefix}.missing_head:{row['mission_id']}")
        manager._reject_executable_checkout_configuration(head)


def _pin(manager, ref: str, build, prefix: str = _CHILD) -> str:
    """The commit pinned under ``ref``, pinning ``build()`` create-only when none is."""
    candidate = _pinned(manager, ref)
    if candidate is None:
        candidate = build()
        # Create-only: a concurrent composer that pinned first wins.
        created = manager._run_git(manager.repository_root, "update-ref", ref, candidate, "0" * 40)
        if created.returncode:
            candidate = _pinned(manager, ref)
            if candidate is None:
                raise ProgramCandidateRefused(f"{prefix}.pin_failed:{ref}")
    return candidate


def compose(manager, *, program: str, child: str, base: str, heads: list[dict]) -> dict:
    """Pin ``heads`` (mission_id/head rows in integration order) merged onto ``base``.

    Identical program, child, base and heads reuse the commit already
    pinned under the same ref.
    """
    _check_inputs(manager, base, heads, _CHILD)
    inputs = {"program": program, "child": child, "base": base,
              "dependency_heads": [{"mission_id": row["mission_id"], "head": row["head"]} for row in heads]}
    digest = hashlib.sha256(canonical_json_bytes(inputs)).hexdigest()
    ref = _ref(manager, REF_ROOT, (program, child), digest)
    candidate = _pin(manager, ref, lambda: _merge_heads(manager, base, heads))
    return {**inputs, "ref": ref, "digest": f"sha256:{digest}", "candidate": candidate}


def child_candidate(graph, mission_id, *, base: str, manager) -> dict | None:
    """The candidate manifest for a dependent Program child, or None to keep the approved base.

    ``manager`` returns the WorktreeManager of the core checkout; it is
    only opened for a dependent child.
    """
    plan = _plan(graph, mission_id)
    if plan is None:
        return None
    revision_id, program, dependencies = plan
    heads = []
    for dependency in dependencies:
        head = delivered_head(graph, dependency)
        if head is None:
            raise ProgramCandidateRefused(f"program_candidate.missing_head:{dependency}")
        heads.append({"mission_id": dependency, "head": head})
    return {"revision": revision_id, **compose(manager(), program=program, child=str(mission_id),
                                                base=str(base), heads=heads)}


def launch_candidate(service, mission_id, repository) -> tuple[dict | None, str | None]:
    """(manifest, None) to launch, (None, None) for the approved base, or (None, queue reason)."""
    from .runner.worktrees import WorktreeError
    try:
        manifest = child_candidate(service.graph, mission_id, base=str(repository.get("base_commit")),
                                   manager=lambda: service._worktree_manager(repository["root"]))
    except ProgramCandidateRefused as exc:
        return None, f"queued: program child waits for its candidate ({exc.reason})"
    except WorktreeError as exc:
        return None, f"queued: program child waits for its candidate (program_candidate.compose_failed:{exc})"
    return manifest, None


def _combined_changes(manager, base: str, commit: str, heads: list[dict], writable: list[str]) -> list[str]:
    """The paths ``commit`` changes from ``base``, once every head is its ancestor and every path is owned."""
    for row in heads:
        if manager._run_git(manager.repository_root, "merge-base", "--is-ancestor", row["head"], commit).returncode:
            raise ProgramCandidateRefused(f"{_COMBINED}.head_not_ancestor:{row['mission_id']}")
    listed = manager._git(manager.repository_root, "diff", "--name-only", "--no-renames", "-z", base, commit)
    changed = sorted(filter(None, listed.split("\0")))
    for path in changed:
        if not any(path_within(path, ceiling) for ceiling in writable):
            raise ProgramCandidateRefused(f"{_COMBINED}.authority_overrun:{path}")
    return changed


def combined_candidate(graph, revision_id, *, base: str, manager) -> dict:
    """The pinned combined candidate of every child of a Program revision.

    Each child's latest delivered head is merged onto ``base`` in the
    revision's integration_order; ``manager`` returns the WorktreeManager
    of the core checkout. Every refusal is raised before anything is
    pinned, and identical revision, base and heads reuse the pinned commit.
    """
    try:
        contract = reload_program_revision(graph, revision_id).contract.to_dict()
    except ProgramContractError as exc:
        raise ProgramCandidateRefused(f"{_COMBINED}.revision_unverified:{revision_id}") from exc
    heads = []
    for mission_id in contract["integration_order"]:
        head = delivered_head(graph, mission_id)
        if head is None:
            raise ProgramCandidateRefused(f"{_COMBINED}.missing_head:{mission_id}")
        heads.append({"mission_id": str(mission_id), "head": head})
    git, base = manager(), str(base)
    _check_inputs(git, base, heads, _COMBINED)
    program, writable = str(contract["program_id"]), list(contract["owner_authority"]["writable_paths"])
    inputs = {"revision": str(revision_id), "program": program, "base": base, "child_heads": heads}
    digest = hashlib.sha256(canonical_json_bytes(inputs)).hexdigest()
    ref = _ref(git, COMBINED_REF_ROOT, (program,), digest, _COMBINED)

    def build() -> str:
        merged = _merge_heads(git, base, heads, _COMBINED)
        _combined_changes(git, base, merged, heads, writable)
        return merged

    commit = _pin(git, ref, build, _COMBINED)
    return {**inputs, "changed_paths": _combined_changes(git, base, commit, heads, writable),
            "ref": ref, "digest": f"sha256:{digest}", "commit": commit}


def final_proof_commands(contract: dict) -> list[dict]:
    """Each final proof requirement as the one verification command its shell words name."""
    if not contract["final_proof_requirements"]:
        raise ProgramCandidateRefused(f"{_SETTLE}.final_proof_undeclared")
    commands = []
    for requirement in contract["final_proof_requirements"]:
        try:
            argv = shlex.split(requirement)
        except ValueError:
            argv = []
        if not argv:
            raise ProgramCandidateRefused(f"{_SETTLE}.final_proof_invalid:{requirement}")
        commands.append({"requirement": str(requirement), "argv": argv})
    return commands


def _revision(graph, revision_id):
    try:
        return reload_program_revision(graph, revision_id)
    except ProgramContractError as exc:
        raise ProgramCandidateRefused(f"{_SETTLE}.revision_unverified:{revision_id}") from exc


def _linked(graph, revision_id, node_type: str, edge_type: str, field: str, value: str) -> list:
    nodes = [node for _edge, node in graph.neighbors(revision_id, edge_type=edge_type, direction="in")
             if node.type == node_type and node.payload.get(field) == value]
    return sorted(nodes, key=lambda node: (node.created_at, node.id))


def final_proofs(graph, revision_id) -> list:
    """The revision's final proof Evidence, oldest first."""
    return _linked(graph, revision_id, "Evidence", "derived_from", "kind", FINAL_PROOF_KIND)


def settlements(graph, revision_id) -> list:
    """The revision's settlement Receipts, oldest first; the first is its delivered result."""
    return _linked(graph, revision_id, "Receipt", "receipt_of", "effect", SETTLEMENT_EFFECT)


def _undelivered(contract: dict, state_of) -> str | None:
    waiting = [str(mission_id) for mission_id in contract["integration_order"]
               if state_of(mission_id) not in DELIVERED_STATES]
    return f"{_SETTLE}.children_undelivered:" + ",".join(waiting) if waiting else None


def _moved(expected: dict, recorded) -> str | None:
    """The first bound field whose recorded value no longer matches, or None."""
    return next((field for field in expected if recorded.get(field) != expected[field]), None)


def _superseded(graph, revision_id) -> bool:
    return any(_is_revision(other) for _edge, other in
               graph.neighbors(revision_id, edge_type="supersedes", direction="in"))


def _expected(graph, revision, contract: dict) -> dict:
    """The proof binding's graph-recorded fields as they stand now."""
    return {"revision": revision.node_id, "contract_digest": revision.digest,
            "base": str(contract["repository"]["base_strategy"]["commit"]),
            "child_heads": [{"mission_id": str(mission_id), "head": delivered_head(graph, mission_id)}
                            for mission_id in contract["integration_order"]],
            "final_proof_requirements": [row["requirement"] for row in final_proof_commands(contract)]}


def _moved_since(graph, binding: dict, state_of) -> str | None:
    """The first settled input that changed since the proof ran, re-read from the graph now."""
    revision = _revision(graph, binding["revision"])
    if _superseded(graph, revision.node_id):
        return "revision_superseded"
    contract = revision.contract.to_dict()
    if _undelivered(contract, state_of):
        return "child_states"
    return _moved(_expected(graph, revision, contract), binding)


def _bound(graph, revision_id, manager) -> tuple[dict, str, list[dict]]:
    """(binding, digest, commands) for the revision's combined candidate as it stands now."""
    revision = _revision(graph, revision_id)
    contract = revision.contract.to_dict()
    commands = final_proof_commands(contract)
    combined = combined_candidate(graph, revision_id, base=str(contract["repository"]["base_strategy"]["commit"]),
                                  manager=manager)
    binding = {"revision": revision.node_id, "contract_digest": revision.digest, "program": combined["program"],
               "base": combined["base"], "child_heads": combined["child_heads"], "commit": combined["commit"],
               "ref": combined["ref"], "final_proof_requirements": [row["requirement"] for row in commands]}
    return binding, "sha256:" + hashlib.sha256(canonical_json_bytes(binding)).hexdigest(), commands


def _observe_final_proof(git, binding: dict, commands: list[dict], *, runner_factory, receipt_validator) -> list:
    """Every command's qualified-receipt observation in a detached checkout of the combined commit."""
    from . import external_candidate as checks
    from .manifest import generate_manifest
    repo, base, commit = git.repository_root, binding["base"], binding["commit"]
    scratch = Path(tempfile.mkdtemp(prefix="agentos-program-proof-"))
    worktree, evidence_root = scratch / "candidate", scratch / "verification"
    try:
        git._reject_executable_checkout_configuration(commit)
        manifest = generate_manifest(repo, base, commit)
        checks._prepare(repo, worktree, commit, checks._preparation_env(repo))
        runner = (runner_factory or checks._default_runner)(evidence_root)
        bound = SimpleNamespace(base_commit=base, head_commit=commit)
        return [{"requirement": row["requirement"], **checks._observe(
            runner, row["argv"], worktree=worktree.resolve(), evidence_root=evidence_root.resolve(), policy=bound,
            manifest=manifest.to_dict(), digest=manifest.digest,
            validator=receipt_validator or checks._default_validator)} for row in commands]
    except (RuntimeError, ValueError, OSError) as exc:
        code = getattr(exc, "code", None) or type(exc).__name__
        raise ProgramCandidateRefused(f"{_SETTLE}.proof_unprepared:{code}") from exc
    finally:
        checks._discard(repo, scratch, worktree)


def _record_proof(graph, binding: dict, digest: str, observations: list):
    failed = next((row for row in observations if not row["passed"]), None)
    payload = {"kind": FINAL_PROOF_KIND, "binding": binding, "binding_digest": digest,
               "verdict": "fail" if failed else "pass",
               "reason": f"{failed['requirement']}:{failed['reason']}" if failed else None,
               "observations": observations}
    with graph.transaction() as tx:
        proof = tx.put_node("Evidence", payload, {"creator": "agentos"})
        tx.put_edge(proof.id, binding["revision"], "derived_from")
    return proof


def _settling_reads(tx) -> tuple:
    """(graph reads, state reader) for the checks inside the settlement's write transaction.

    Every read goes through ``tx``'s own connection, after the commit-order
    lock that transaction took on entry: no read cache, snapshot or second
    transaction, and each child's canonical mission row rather than an
    injected reader.
    """
    from .storage.graph import BoundReads
    reads = BoundReads(tx)
    return reads, lambda mission_id: mission_state(reads, mission_id)


def _record_settlement(graph, binding: dict, digest: str, proof, state_of) -> tuple:
    """(receipt, None) for the revision's one settlement Receipt, or (None, the input that moved).

    The proof's inputs are re-read inside the write transaction, so a
    change racing the proof can never settle on it.
    """
    with graph.transaction() as tx:
        reads, state_of = _settling_reads(tx)
        earlier = settlements(reads, binding["revision"])
        if earlier:
            return earlier[0], None
        moved = _moved_since(reads, binding, state_of)
        if moved:
            return None, moved
        receipt = tx.put_node("Receipt", {
            "effect": SETTLEMENT_EFFECT, "state": "delivered", "program": binding["program"],
            "revision": binding["revision"], "commit": binding["commit"], "ref": binding["ref"],
            "final_proof": proof.id, "binding": binding, "binding_digest": digest}, {"creator": "agentos"})
        tx.put_edge(receipt.id, binding["revision"], "receipt_of")
        tx.put_edge(receipt.id, proof.id, "derived_from")
    return receipt, None


def _delivered(receipt) -> dict:
    payload = receipt.payload
    return {"revision": payload["revision"], "state": "delivered", "reason": None, "commit": payload["commit"],
            "ref": payload["ref"], "settlement": receipt.id, "final_proof": payload["final_proof"],
            "binding_digest": payload["binding_digest"]}


def _outcome(revision_id, state: str, reason: str, proof=None) -> dict:
    found = {} if proof is None else {"commit": proof.payload["binding"]["commit"], "final_proof": proof.id,
                                      "binding_digest": proof.payload["binding_digest"]}
    return {"revision": str(revision_id), "state": state, "reason": reason, **found}


def settle_program(graph, revision_id, *, manager, state_of=None, runner_factory=None,
                   receipt_validator=None) -> dict:
    """Settle a revision's delivered children as one candidate-bound result, or name why not.

    ``manager`` returns the WorktreeManager of the Program's repository;
    ``state_of``, ``runner_factory`` and ``receipt_validator`` default to
    the canonical mission row and the contained runner and validator. The
    outcome's ``state`` is ``delivered``, ``waiting`` while a child is not
    DRAFT_READY or MERGED, or ``held`` with a named ``reason``.
    """
    from .runner.worktrees import WorktreeError
    settled = settlements(graph, revision_id)
    if settled:
        return _delivered(settled[0])
    reader = state_of or (lambda mission_id: mission_state(graph, mission_id))
    try:
        waiting = _undelivered(_revision(graph, revision_id).contract.to_dict(), reader)
        if waiting:
            return _outcome(revision_id, "waiting", waiting)
        binding, digest, commands = _bound(graph, revision_id, manager)
        proof = next((node for node in reversed(final_proofs(graph, revision_id))
                      if node.payload.get("binding_digest") == digest), None)
        if proof is None:
            proof = _record_proof(graph, binding, digest, _observe_final_proof(
                manager(), binding, commands, runner_factory=runner_factory, receipt_validator=receipt_validator))
        if proof.payload["verdict"] != "pass":
            return _outcome(revision_id, "held", f"{_SETTLE}.failed_final_proof:{proof.payload['reason']}", proof)
        receipt, moved = _record_settlement(graph, binding, digest, proof, reader)
        if moved:
            return _outcome(revision_id, "held", f"{_SETTLE}.stale_final_proof:{moved}", proof)
        return _delivered(receipt)
    except ProgramCandidateRefused as exc:
        return _outcome(revision_id, "held", exc.reason)
    except WorktreeError as exc:
        return _outcome(revision_id, "held", f"{_SETTLE}.compose_failed:{exc}")


def settlement_view(graph, revision_id, *, state_of=None) -> dict:
    """The revision's delivered, verified, waiting or held result from durable records; writes nothing.

    Without Git it cannot recompose, so a proof is current while its
    revision is unsuperseded and its contract digest, base, child heads and
    requirements match the graph.
    """
    settled = settlements(graph, revision_id)
    if settled:
        return _delivered(settled[0])
    try:
        revision = _revision(graph, revision_id)
        contract = revision.contract.to_dict()
        waiting = _undelivered(contract, state_of or (lambda mission_id: mission_state(graph, mission_id)))
        if waiting:
            return _outcome(revision_id, "waiting", waiting)
        expected = _expected(graph, revision, contract)
    except ProgramCandidateRefused as exc:
        return _outcome(revision_id, "held", exc.reason)
    proofs = final_proofs(graph, revision_id)
    if not proofs:
        return _outcome(revision_id, "held", f"{_SETTLE}.missing_final_proof")
    proof = proofs[-1]
    moved = "revision_superseded" if _superseded(graph, revision_id) else _moved(expected, proof.payload["binding"])
    if moved:
        return _outcome(revision_id, "held", f"{_SETTLE}.stale_final_proof:{moved}", proof)
    if proof.payload["verdict"] != "pass":
        return _outcome(revision_id, "held", f"{_SETTLE}.failed_final_proof:{proof.payload['reason']}", proof)
    return _outcome(revision_id, "verified", f"{_SETTLE}.settlement_pending", proof)


def current_program_revisions(graph) -> list[str]:
    """Every recorded Program revision no later revision supersedes."""
    return sorted(node.id for node in graph.iter_type("Idea", payload={"kind": PROGRAM_REVISION_KIND})
                  if not _superseded(graph, node.id))


def reconcile_settlements(service, **seams) -> list[dict]:
    """Settle every current Program revision; the service's restart-safe sweep calls this.

    An unexpected failure holds only its own revision, named
    ``program_settlement.reconcile_failed:<error>``.
    """
    outcomes = []
    for revision_id in current_program_revisions(service.graph):
        root = str(service.graph.get(revision_id).payload.get("repository_root"))
        try:
            outcomes.append(settle_program(service.graph, revision_id,
                                           manager=lambda root=root: service._worktree_manager(root), **seams))
        except Exception as exc:  # noqa: BLE001 - one Program never stops the sweep
            outcomes.append(_outcome(revision_id, "held", f"{_SETTLE}.reconcile_failed:{type(exc).__name__}"))
    return outcomes
