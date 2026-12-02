"""Compose an ordered, reviewed PR train and gate its exact top commit once.

Callers supply review-bound PullRequestRecords and the readiness evidence
``select`` orders; review authority stays outside this primitive.
Composition never pushes or rewrites baselines.
A canonically red train can be bisected to one culprit and a green survivor
train of the other PRs.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
import tempfile
import time

from .deliver import (
    DeliveryError, DeliveryPreflightRefused, GitHubDraftRemote, PullRequestRecord,
    _environment_blocked, _protected_gate,
)


def _records(records: Sequence[PullRequestRecord], minimum: int = 2,
             ) -> tuple[PullRequestRecord, ...]:
    records = tuple(records)
    if not minimum <= len(records) <= 5:
        raise DeliveryError("merge.train_size_invalid", len(records))
    if any(record.base_branch != "main" for record in records):
        raise DeliveryError("merge.branch_not_supported")
    if (len({record.repository for record in records}) != 1
            or len({record.number for record in records}) != len(records)
            or any(record.head_branch == "main" for record in records)):
        raise DeliveryError("merge.train_inputs_invalid")
    return records


def _live_inputs(remote, records):
    """Observe every input, retaining moved or deleted heads as stale evidence."""
    live = []
    for record in records:
        try:
            live.append({"number": record.number,
                         **remote.resolve_merge_inputs(record)})
        except DeliveryError as exc:
            if exc.code not in {"merge.head_changed", "github.remote_ref_missing"}:
                raise
            live.append({"number": record.number, "error_code": exc.code,
                         "detail": exc.detail})
    return live


def _expected_inputs(records, base):
    return [{"number": record.number, "base": base,
             "candidate": record.head_commit} for record in records]


def _commit_info(remote, root, commit):
    sha, tree, parents = remote._run_git_at(
        root, "show", "-s", "--format=%H%n%T%n%P", commit,
        timeout=30).stdout.splitlines()
    return sha, tree, parents.split()


def _merge_one(remote, scratch, entry, previous, evidence):
    merge = remote._run_git_at(
        scratch, "-c", "user.name=Agent OS", "-c",
        "user.email=agentos@localhost", "merge", "--no-ff", "--no-edit",
        entry["candidate"], timeout=60)
    if merge.returncode:
        paths = remote._run_git_at(
            scratch, "diff", "--name-only", "--diff-filter=U", timeout=30)
        evidence["conflicting_pr"] = entry["number"]
        remote._textual_conflict(evidence, merge, sorted(paths.stdout.splitlines()))
        return False
    commit, tree, parents = _commit_info(remote, scratch, "HEAD")
    # Git reports success without a commit for an already-merged head. Refuse
    # that case rather than claiming one merge per PR when none was created.
    if commit == previous or parents != [previous, entry["candidate"]]:
        evidence.update(error_code="merge.train_parents_invalid",
                        failed_pr=entry["number"])
        return False
    entry["merge_commit"] = commit
    evidence.update(prospective=commit, tree=tree, parents=parents)
    return True


def _gate_result(evidence, receipt):
    binding = receipt.get("binding") or {}
    if (binding.get("head_commit") != evidence["prospective"]
            or binding.get("tree") != evidence["tree"]):
        evidence["error_code"] = "merge.gate_binding_invalid"
        return
    result = receipt.get("result") or {}
    evidence["gate_receipt"] = receipt
    evidence["command"] = " ".join(binding.get("command") or [])
    for field in ("failed_modules", "wedged_modules", "shard_execution_sources",
                  "infrastructure_blockers"):
        evidence[field] = list(result.get(field) or [])
    evidence["shard_counts"] = dict(result.get("shard_counts") or {})
    evidence["exit_code"] = result.get("exit_code")
    evidence["elapsed_seconds"] = result.get("duration_seconds", 0.0)
    if result.get("passed") is True:
        evidence["disposition"] = "green"
    elif _environment_blocked(evidence["failed_modules"],
                              evidence["infrastructure_blockers"],
                              evidence["wedged_modules"]):
        evidence["disposition"] = "infrastructure_blocked"
    elif evidence["wedged_modules"]:
        evidence["disposition"] = "canonical_gate_wedged"
    else:
        evidence["disposition"] = "canonical_gate_failed"


def compose_and_gate(
    remote: GitHubDraftRemote, records: Sequence[PullRequestRecord], *,
    gate_candidate: Callable[[str], dict], protected_verifier=None,
    base: str | None = None,
) -> dict:
    """Merge 2–5 PR heads onto current main in order and gate only the top SHA.

    Evidence follows prospective_deploy_gate, with ordered ``pull_requests``
    entries containing ``number``, ``candidate`` and ``merge_commit``. Invalid
    train arguments raise DeliveryError before Git work; composition, stale
    inputs and gate failures return non-green evidence. Scratch is reclaimed
    before returning, while merge objects remain available for ``push``.
    A ``base`` the caller scoped its gate to must still be main, else the
    evidence is ``stale_inputs`` before any gate call.
    """
    return _compose_and_gate(remote, _records(records), gate_candidate,
                             protected_verifier, base)


def changed_paths(remote: GitHubDraftRemote, base: str, head: str) -> frozenset[str] | None:
    """Every path ``head`` changes since its merge base with ``base``.

    Renames are split, so both the old and the new path count. None when Git
    cannot say or the change is empty: unknown evidence never joins a train.
    """
    result = remote._run_git_at(
        Path(remote.repository_root), "diff", "--name-only", "--no-renames", "-z",
        f"{base}...{head}", timeout=60)
    paths = frozenset(filter(None, result.stdout.split("\0")))
    return paths if result.returncode == 0 and paths else None


def select(candidates: Sequence[dict], *, include) -> list[dict]:
    """Choose one train in delivery order, or nothing.

    Each candidate names its ``key``, ``repository``, sortable delivery
    ``order``, ``ready`` (True only for complete, clean evidence) and
    ``paths`` (None when unknown). Candidates join greedily while they share
    ``include``'s repository and their paths stay disjoint from every earlier
    member; at most five join. A train needs two members including ``include``.
    """
    repository = next((c.get("repository") for c in candidates if c.get("key") == include), None)
    chosen, claimed = [], set()
    for candidate in sorted(candidates, key=lambda c: c["order"]):
        paths = candidate.get("paths")
        if (len(chosen) == 5 or repository is None or candidate.get("repository") != repository
                or candidate.get("ready") is not True or not paths or claimed & paths):
            continue
        chosen.append(candidate)
        claimed |= paths
    return chosen if len(chosen) >= 2 and include in {c["key"] for c in chosen} else []


def _compose_and_gate(remote, records, gate_candidate, protected_verifier,
                      pinned_base=None):
    """Compose and gate 1–5 validated records; a pinned base must still be main."""
    evidence = dict(
        command="python3 tools/release_gate.py", base=None, prospective=None,
        tree=None, parents=[], exit_code=None, elapsed_seconds=0.0,
        failed_modules=[], wedged_modules=[], shard_execution_sources=[],
        shard_counts={"fly": 0, "mac_local": 0, "fallback": 0},
        disposition="operational_failure",
        pull_requests=[dict(number=r.number, candidate=r.head_commit,
                            merge_commit=None) for r in records])
    started = time.monotonic()
    scratch_parent = Path(tempfile.mkdtemp(prefix="agentos-merge-train-"))
    scratch = scratch_parent / "worktree"
    registered = False
    expected = None
    try:
        live = _live_inputs(remote, records)
        base = live[0].get("base") if pinned_base is None else pinned_base
        evidence["base"] = base
        expected = _expected_inputs(records, base)
        if live != expected:
            evidence.update(disposition="stale_inputs", live=live)
            return evidence
        remote._git("fetch", "--quiet", "origin", "main",
                    *(record.head_branch for record in records))
        for commit in [base, *(record.head_commit for record in records)]:
            remote._git("cat-file", "-e", f"{commit}^{{commit}}")
        remote._git("worktree", "add", "--quiet", "--detach", str(scratch), base)
        registered = True
        previous = base
        for entry in evidence["pull_requests"]:
            if not _merge_one(remote, scratch, entry, previous, evidence):
                return evidence
            previous = entry["merge_commit"]
        _gate_result(evidence, gate_candidate(previous))
        if evidence["disposition"] == "green":
            _protected_gate(evidence, protected_verifier, scratch, previous)
        return evidence
    except DeliveryError as exc:
        if exc.code == "github.graphql_quota_exhausted":
            raise
        evidence.update(disposition="operational_failure", error_code=exc.code,
                        output=remote._bounded(str(exc.detail or exc)))
        return evidence
    except Exception as exc:
        evidence.update(disposition="operational_failure",
                        error_code=type(exc).__name__, output=remote._bounded(str(exc)))
        return evidence
    finally:
        # Every verdict is bound to live inputs, including conflicts and a
        # gate that raised before producing a receipt.
        try:
            if expected is not None and evidence["disposition"] != "stale_inputs":
                live = _live_inputs(remote, records)
                if live != expected:
                    evidence.update(disposition="stale_inputs", live=live)
        except Exception as exc:
            code = exc.code if isinstance(exc, DeliveryError) else type(exc).__name__
            evidence.update(disposition="operational_failure", error_code=code,
                            output=remote._bounded(str(exc)))
        if evidence["disposition"] == "green":
            evidence["release_proof"] = "full_deploy_gate"
        evidence["elapsed_seconds"] = max(
            float(evidence.get("elapsed_seconds") or 0),
            round(time.monotonic() - started, 3))
        remote._finish_merge_cleanup(evidence, scratch_parent, scratch, registered)


def push(
    remote: GitHubDraftRemote, records: Sequence[PullRequestRecord], evidence: dict, *,
    before_push: Callable[[], None] | None = None,
) -> dict:
    """Lease-push the green train's exact top commit; refuse changed inputs.

    A single-PR train is accepted only as green evidence, which compose_and_gate
    never produces for one PR; bisect_and_gate's survivor train can.

    Like push_gated_main, refusals raise DeliveryPreflightRefused (bound to the
    first record) and transport failures DeliveryError. Every head is checked
    immediately before the main lease push, then ``before_push`` may refuse by
    raising DeliveryError. The lease closes main's check/push race; PR checks
    have today's preflight semantics.
    """
    records = _records(records, minimum=1)
    try:
        base, top = _preflight(remote, records, evidence)
        if before_push is not None:
            before_push()
    except DeliveryError as exc:
        raise DeliveryPreflightRefused(exc, record=records[0], prospective=evidence.get("prospective"),
                                       expected_base=evidence.get("base")) from exc
    ref = "refs/heads/main"
    remote._git("push", "origin", f"--force-with-lease={ref}:{base}", f"{top}:{ref}")
    observed = remote._remote_ref(ref, required=True)
    if observed != top:
        raise DeliveryError("merge.main_push_mismatch", {"expected": top, "observed": observed})
    return dict(merged=True, reason="ok", sha=top, base=base, mechanical=True)


def _preflight(remote, records, evidence):
    entries = evidence.get("pull_requests") or []
    if (evidence.get("disposition") != "green"
            or [(e.get("number"), e.get("candidate")) for e in entries]
            != [(r.number, r.head_commit) for r in records]):
        raise DeliveryError("merge.train_not_green")
    base, top = evidence["base"], evidence["prospective"]
    receipt = evidence.get("gate_receipt") or {}
    binding = receipt.get("binding") or {}
    if (binding.get("head_commit") != top
            or binding.get("tree") != evidence["tree"]
            or (receipt.get("result") or {}).get("passed") is not True):
        raise DeliveryError("merge.gate_binding_invalid")
    previous = base
    for entry in entries:
        sha, tree, parents = _commit_info(remote, remote.repository_root,
                                          entry["merge_commit"])
        if sha != entry["merge_commit"] or parents != [previous, entry["candidate"]]:
            raise DeliveryError("merge.train_parents_invalid", entry["number"])
        previous = sha
    if previous != top or tree != evidence["tree"]:
        raise DeliveryError("merge.invalid_prospective")
    live = _live_inputs(remote, records)
    if live != _expected_inputs(records, base):
        raise DeliveryError("merge.inputs_changed", live)
    return base, top


def _train_matches(evidence, records):
    entries = evidence.get("pull_requests") or []
    return ([(e.get("number"), e.get("candidate")) for e in entries]
            == [(r.number, r.head_commit) for r in records]
            and all(e.get("merge_commit") for e in entries))


def bisect_and_gate(
    remote: GitHubDraftRemote, records: Sequence[PullRequestRecord],
    red_evidence: dict, *, gate_candidate: Callable[[str], dict],
    protected_verifier=None,
) -> dict:
    """Find the first PR whose prefix turns a red train's gate red.

    Only ``canonical_gate_failed`` evidence for exactly these 2–5 records is
    bisected; anything else returns with no gate call. Prefixes are composed on
    the red train's base in delivery order, so the bisection costs at most
    ceil(log2 n) gate runs, plus one run of the remaining PRs in their original
    order unless the culprit was last (its green n-1 prefix is then the
    survivor train). The result holds ``culprit`` (PR number or None),
    ``culprit_evidence`` (its smallest red prefix), ``survivors`` (records),
    ``train`` (green survivor evidence for ``push``, else None), ``evidence``
    (the decisive evidence, including any sub-run that was neither green nor
    canonically red, which stops bisection) and ``gate_runs``.
    """
    records = _records(records)
    result = dict(culprit=None, culprit_evidence=None, survivors=[], train=None,
                  evidence=red_evidence, gate_runs=0)
    if (red_evidence.get("disposition") != "canonical_gate_failed"
            or not _train_matches(red_evidence, records)):
        return result

    def gate(commit):
        result["gate_runs"] += 1
        return gate_candidate(commit)

    def run(train):
        evidence = _compose_and_gate(remote, train, gate, protected_verifier,
                                     red_evidence["base"])
        result["evidence"] = evidence
        return evidence["disposition"]

    # Prefix ``high`` is known red; every prefix below ``low`` is green.
    low, high, red, green = 1, len(records), red_evidence, None
    while low < high:
        middle = (low + high) // 2
        disposition = run(records[:middle])
        if disposition == "green":
            low, green = middle + 1, result["evidence"]
        elif disposition == "canonical_gate_failed":
            high, red = middle, result["evidence"]
        else:
            return result
    survivors = records[:high - 1] + records[high:]
    result.update(culprit=records[high - 1].number, culprit_evidence=red,
                  survivors=list(survivors))
    if high == len(records):
        result["evidence"] = green
    elif run(survivors) != "green":
        return result
    result["train"] = result["evidence"]
    return result
