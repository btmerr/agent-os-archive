"""Import and verify a candidate another harness produced (roadmap C09).

The owner supplies an acceptance policy: a JSON file outside the candidate
tree naming ``repository``, ``base_commit``, ``head_commit``, ``checks`` and
``network: false``, together with the SHA-256 of its exact bytes. The digest
binds the policy's content; it is not proof of who wrote it. Import validates
the policy and both commits before anything is checked out, freezes the
checks and identities, and rejects a missing or mismatched policy before any
candidate code runs.

``import_candidate`` then computes Agent OS's own changed-file manifest,
scans the added lines (E03), prepares a disposable detached worktree with
repository hooks, filters and attribute drivers disabled, and runs each
policy check through the contained verification runner. A check passes only
with a qualified receipt: a current-schema verification receipt whose
binding digest holds, that names this exact command, base and head, records
an applied, network-denied containment boundary, and that the shared receipt
validator accepts against the live worktree. The receipts are retained.

The record keeps three histories apart: what Agent OS observed (commits,
manifest, scan, each check and its receipt), what it only received (the
source and any claims such as "reviewed" or "approved", which establish
nothing and stay unverified), and what it never observed (authorization,
tool execution and independent review before import). ``status`` re-reads
that evidence for the exact repository, base, head and policy digest; any
change reads as stale, and a record without a bound policy and qualified
receipts reads as unverified. Import never executes a received tool request
or a repository hook, grants a credential, approves code or merges it.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import json
from pathlib import Path
import re
import shutil
import tempfile
import time

from .git_inspection import (
    READ_ONLY_CONFIG, READ_ONLY_ENV, GitInspectionError, capture, check, execute, require_object_id,
)

STORE = "external-candidates.jsonl"
SCHEMA = "agentos.external-candidate.v2"
POLICY_FIELDS = frozenset({"repository", "base_commit", "head_commit", "checks", "network"})
QUALIFIED_PROVIDERS = frozenset({"seatbelt", "machine-cell"})
UNOBSERVED = ["authorization before import", "tool execution before import", "independent review"]
AUTHORITY = ("none: import never executes received requests or repository hooks, "
             "grants credentials, approves or merges")
POLICY_BINDING = "the digest binds the policy's exact bytes, not the identity of its author"


class ExternalCandidateError(ValueError):
    """A refusal reported as ``{"error": code}`` before anything is recorded."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code, self.detail = code, detail


@dataclass(frozen=True)
class Policy:
    """The owner's acceptance policy, frozen for one import or status read."""

    path: Path
    digest: str
    repository: str
    base_commit: str
    head_commit: str
    checks: tuple[tuple[str, ...], ...]


def _git(repo, *args: str, env=None, allow_stderr=False) -> str:
    """Trusted Git: pinned binary, scrubbed environment, hooks and fsmonitor off."""
    return capture(list(args), cwd=Path(repo), operation=f"external.{args[0]}", stage="external_candidate",
                   env=env or READ_ONLY_ENV, config=READ_ONLY_CONFIG, text=True,
                   allow_stderr=allow_stderr).strip()


def _commit(repo, revision) -> str:
    sha = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}")
    return require_object_id(sha, operation="external.rev-parse", stage="external_candidate")


def _resolve(repo, revision) -> str:
    try:
        return _commit(repo, revision)
    except GitInspectionError as exc:
        raise ExternalCandidateError("candidate_unresolvable", f"{revision}: {exc.code}") from exc


def _preparation_env(repo) -> dict:
    """Read attributes from the empty tree so no candidate file names a filter or diff driver."""
    empty_tree = _git(repo, "hash-object", "-t", "tree", "/dev/null")
    return {**READ_ONLY_ENV, "GIT_ATTR_SOURCE": empty_tree}


def _candidate_roots(repo) -> list[Path]:
    roots = [Path(repo).resolve()]
    for flag in ("--show-toplevel", "--git-common-dir"):
        try:
            roots.append(Path(_git(repo, "rev-parse", "--path-format=absolute", flag)).resolve())
        except GitInspectionError as exc:
            raise ExternalCandidateError("candidate_unresolvable", f"{flag}: {exc.code}") from exc
    return roots


def _policy_body(raw: bytes) -> dict:
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ExternalCandidateError("policy_invalid", "the policy is not UTF-8 JSON") from exc
    if not isinstance(body, dict) or set(body) != POLICY_FIELDS:
        raise ExternalCandidateError("policy_invalid", "fields must be exactly " + ", ".join(sorted(POLICY_FIELDS)))
    if body["network"] is not False:
        raise ExternalCandidateError("policy_invalid", "network must be false")
    if not isinstance(body["repository"], str) or not Path(body["repository"]).is_absolute():
        raise ExternalCandidateError("policy_invalid", "repository must be an absolute path")
    for field in ("base_commit", "head_commit"):
        if not isinstance(body[field], str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", body[field]):
            raise ExternalCandidateError("policy_invalid", f"{field} must be a full commit id")
    checks = body["checks"]
    if (not isinstance(checks, list) or not 1 <= len(checks) <= 100
            or any(not isinstance(argv, list) or not argv for argv in checks)
            or any(not isinstance(word, str) or not word or "\0" in word or len(word) > 4096
                   for argv in checks for word in argv)):
        raise ExternalCandidateError("policy_invalid", "checks must be 1-100 non-empty argument lists")
    return body


def load_policy(repo, path, digest, *, base=None, head=None) -> Policy:
    """Validate the owner's policy and pin it to this repository before any checkout."""
    if path is None or not str(path).strip() or not digest:
        raise ExternalCandidateError("policy_required", "pass --policy and --policy-digest")
    try:
        resolved = Path(path).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ExternalCandidateError("policy_required", f"the policy file is unreadable: {path}") from exc
    if any(resolved.is_relative_to(root) for root in _candidate_roots(repo)):
        raise ExternalCandidateError("policy_inside_candidate", "keep the policy outside the candidate tree")
    try:
        raw = resolved.read_bytes()
    except OSError as exc:
        raise ExternalCandidateError("policy_required", f"the policy file is unreadable: {path}") from exc
    observed = hashlib.sha256(raw).hexdigest()
    if not hmac.compare_digest(observed.encode(), str(digest).strip().removeprefix("sha256:").encode()):
        raise ExternalCandidateError("policy_mismatch", f"the policy bytes hash to sha256:{observed}")
    body = _policy_body(raw)
    pinned = {"repository": str(Path(repo).resolve()),
              "base_commit": body["base_commit"] if base is None else _resolve(repo, base),
              "head_commit": body["head_commit"] if head is None else _resolve(repo, head)}
    stated = {**body, "repository": str(Path(body["repository"]).resolve())}
    changed = sorted(field for field, value in pinned.items() if stated[field] != value)
    for field in ("base_commit", "head_commit"):
        if field not in changed and _resolve(repo, body[field]) != body[field]:
            changed.append(field)
    if changed:
        raise ExternalCandidateError("policy_mismatch", "the policy does not name this " + ", ".join(changed))
    return Policy(path=resolved, digest=f"sha256:{observed}", repository=pinned["repository"],
                  base_commit=body["base_commit"], head_commit=body["head_commit"],
                  checks=tuple(tuple(argv) for argv in body["checks"]))


def _reject_shared_attributes(repo) -> None:
    """info/attributes outranks the empty attribute source, so it must be empty."""
    common = Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    attributes = common / "info" / "attributes"
    if attributes.is_symlink() or (attributes.is_file() and attributes.stat().st_size):
        raise ExternalCandidateError("repository_attributes_unsupported", attributes.as_posix())


def _added(diff: str):
    """(path, line, text) for every added line of a zero-context patch."""
    target, cursor = None, 0
    for raw in diff.splitlines():
        hunk = re.match(r"@@ -\S+ \+(\d+)", raw)
        if raw.startswith("+++ "):
            target = raw.removeprefix("+++ b/") if raw.startswith("+++ b/") else None
        elif hunk:
            cursor = int(hunk.group(1))
        elif raw[:1] == "+" and target:
            yield target, cursor, raw[1:]
            cursor += 1


def _scan(repo, policy: Policy, env, *, state_dir, now) -> dict:
    """The E03 secret scan over a diff read without text conversion or external drivers."""
    from . import security_findings as findings
    scanners = findings.coverage()
    try:
        patch = _git(repo, "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--unified=0",
                     "--src-prefix=a/", "--dst-prefix=b/", policy.base_commit, policy.head_commit, env=env)
    except GitInspectionError as exc:
        scanners["secrets"] = {"covered": False, "tool": "agentos built-in patterns",
                               "reason": f"the diff could not be read ({exc.code})"}
        return findings.verdict([], scanners)
    found = findings.apply_exceptions(findings.scan_secrets(_added(patch), policy.head_commit),
                                      findings.load_exceptions(state_dir), now)
    findings._enter_findings(state_dir, found, now)
    return findings.verdict(found, scanners)


def _prepare(repo, worktree: Path, head: str, env) -> None:
    """Detached checkout of the exact head; hooks, filters and attribute drivers never run."""
    result = execute(["worktree", "add", "--detach", "--quiet", str(worktree), head], cwd=Path(repo),
                     operation="external.worktree", stage="external_candidate", env=env, config=READ_ONLY_CONFIG)
    check(result, operation="external.worktree", stage="external_candidate", allow_stderr=True)
    if _commit(worktree, "HEAD") != head:
        raise ExternalCandidateError("candidate_unprepared", "the prepared worktree is not at the head")


def _discard(repo, scratch: Path, worktree: Path) -> None:
    for args in (["worktree", "remove", "--force", str(worktree)], ["worktree", "prune"]):
        try:
            execute(args, cwd=Path(repo), operation="external.worktree", stage="external_candidate",
                    env=READ_ONLY_ENV, config=READ_ONLY_CONFIG)
        except GitInspectionError:
            pass
    shutil.rmtree(scratch, ignore_errors=True)


def _default_runner(output_root: Path):
    from .runner.verify import VerificationRunner
    return VerificationRunner(output_root=output_root)


def _default_validator(receipt, **binding) -> bool:
    from .runner.verify import validate_verification_receipt
    return validate_verification_receipt(receipt, **binding)


def receipt_defect(receipt, argv, base: str, head: str) -> str | None:
    """Why a retained receipt is not qualified, identity-bound proof for this check, or None."""
    from .runner.verify import VERIFICATION_RECEIPT_SCHEMA, _receipt_digest
    binding = receipt.get("binding") if isinstance(receipt, dict) else None
    if (not isinstance(binding, dict) or receipt.get("schema") != VERIFICATION_RECEIPT_SCHEMA
            or receipt.get("binding_digest") != _receipt_digest(binding)):
        return "receipt_missing"
    if (binding.get("argv"), binding.get("base_commit"), binding.get("head_commit")) != (list(argv), base, head):
        return "receipt_mismatch"
    result = receipt.get("result")
    if (not isinstance(result, dict) or result.get("passed") is not True or result.get("exit_code") != 0
            or result.get("timed_out") is not False):
        return "check_failed"
    boundary = binding.get("containment")
    if (binding.get("network") != "denied" or not isinstance(boundary, dict)
            or boundary.get("provider") not in QUALIFIED_PROVIDERS or boundary.get("applied") is not True
            or boundary.get("network") != "denied" or boundary.get("inherited") is True
            or boundary.get("candidate_unchanged") is not True or boundary.get("git_metadata_unchanged") is not True):
        return "containment_missing"
    return None


def _observe(runner, command, *, worktree, evidence_root, policy, manifest, digest, validator) -> dict:
    from .runner.verify import _receipt_digest
    try:
        observed = runner.run(argv=list(command), cwd=worktree, base_commit=policy.base_commit,
                              head_commit=policy.head_commit, manifest_digest=str(digest), manifest=manifest,
                              network=False)
        row = observed.to_dict() if hasattr(observed, "to_dict") else dict(observed)
    except (OSError, ValueError) as exc:
        return {"command": list(command), "exit_code": None, "timed_out": False, "passed": False,
                "receipt_valid": False, "reason": f"runner_error: {type(exc).__name__}", "receipt": None,
                "receipt_digest": None}
    receipt = row.get("receipt")
    reason = None if row.get("exit_code") == 0 and row.get("timed_out") is not True else "check_failed"
    reason = reason or receipt_defect(receipt, command, policy.base_commit, policy.head_commit)
    try:
        valid = reason is None and validator(receipt, cwd=worktree, argv=list(command),
                                             base_commit=policy.base_commit, head_commit=policy.head_commit,
                                             evidence_root=evidence_root, network=False, destinations=None) is True
    except Exception:  # noqa: BLE001 - a validator that cannot decide never qualifies proof
        valid = False
    return {"command": list(command), "exit_code": row.get("exit_code"), "timed_out": row.get("timed_out") is True,
            "passed": valid, "receipt_valid": valid, "reason": reason or (None if valid else "receipt_invalid"),
            "receipt": receipt, "receipt_digest": _receipt_digest(receipt) if isinstance(receipt, dict) else None}


def import_candidate(repo, *, base, head, policy, policy_digest, state_dir, source="", claims=None,
                     runner_factory=_default_runner, receipt_validator=_default_validator, now=None) -> dict:
    from .manifest import generate_manifest
    bound = load_policy(repo, policy, policy_digest, base=base, head=head)
    _reject_shared_attributes(repo)
    env = _preparation_env(repo)
    manifest = generate_manifest(repo, bound.base_commit, bound.head_commit)
    payload, digest = manifest.to_dict(), manifest.digest
    security = _scan(repo, bound, env, state_dir=state_dir, now=now)
    scratch = Path(tempfile.mkdtemp(prefix="agentos-import-"))
    worktree, evidence_root = scratch / "candidate", scratch / "verification"
    observations = []
    try:
        _prepare(repo, worktree, bound.head_commit, env)
        runner = runner_factory(evidence_root)
        for command in bound.checks:
            observations.append(_observe(runner, command, worktree=worktree.resolve(),
                                         evidence_root=evidence_root.resolve(), policy=bound,
                                         manifest=payload, digest=digest, validator=receipt_validator))
    finally:
        _discard(repo, scratch, worktree)
    passed = all(row["passed"] for row in observations) and not security["blocked"]
    record = {
        "schema": SCHEMA, "at": time.time() if now is None else now,
        "repository": bound.repository, "base_commit": bound.base_commit, "head_commit": bound.head_commit,
        "policy_digest": bound.digest, "manifest_digest": digest,
        "policy": {"checks": [list(argv) for argv in bound.checks], "network": False, "binding": POLICY_BINDING},
        "observed": {"checks": observations, "security": {"status": security["status"],
                                                          "blocking": security["blocking"]}},
        "received": {"source": source, "provenance": "unverified",
                     "claims": [{"claim": str(claim), "verified": False} for claim in (claims or [])]},
        "unobserved": list(UNOBSERVED), "authority": AUTHORITY,
        "verdict": "accepted_checks_passed" if passed else "failed",
    }
    with open(Path(state_dir) / STORE, "a") as stream:
        stream.write(json.dumps(record, sort_keys=True) + "\n")
    return record


def _records(state_dir, repository: str) -> list[dict]:
    try:
        lines = (Path(state_dir) / STORE).read_text().splitlines()
    except OSError:
        return []
    rows = []
    for line in filter(None, lines):
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return [row for row in rows if isinstance(row, dict) and "repository" in row and row["repository"] == repository]


def _proof_defect(record: dict, policy: Policy) -> str | None:
    """Re-read the retained evidence; anything short of qualified proof is a defect."""
    from .runner.verify import _receipt_digest
    checks = (record.get("observed") or {}).get("checks") or []
    if [row.get("command") for row in checks] != [list(argv) for argv in policy.checks]:
        return "the recorded checks are not the policy's checks"
    for row in checks:
        receipt = row.get("receipt")
        if (row.get("passed") is not True or row.get("receipt_valid") is not True
                or not isinstance(receipt, dict) or row.get("receipt_digest") != _receipt_digest(receipt)):
            return "a check has no validated receipt"
        defect = receipt_defect(receipt, row["command"], policy.base_commit, policy.head_commit)
        if defect:
            return defect
    if ((record.get("observed") or {}).get("security") or {}).get("status") == "blocked":
        return "security findings block this head"
    return None


def status(repo, head, *, state_dir, policy=None, policy_digest=None, base=None) -> dict:
    """The latest import's verdict, honoured only for the exact repository, base, head and policy."""
    repo_path, head_sha = str(Path(repo).resolve()), _resolve(repo, head)
    bound = (load_policy(repo, policy, policy_digest, base=base, head=head)
             if policy is not None or policy_digest is not None else None)
    rows = _records(state_dir, repo_path)
    if not rows:
        return {"state": "not_imported", "head_commit": head_sha}
    latest = rows[-1]
    if latest.get("head_commit") != head_sha:
        return {"state": "stale", "head_commit": head_sha, "checked_head": latest.get("head_commit"),
                "detail": "the head changed; import and check the replacement"}
    history = {"received": {**(latest.get("received") or {}), "provenance": "unverified"},
               "unobserved": list(UNOBSERVED)}
    if latest.get("schema") != SCHEMA or not latest.get("policy_digest"):
        return {"state": "unverified", "head_commit": head_sha, **history,
                "detail": "a legacy record without a bound policy or qualified receipts proves nothing"}
    if bound is None:
        return {"state": "unverified", "head_commit": head_sha, **history,
                "detail": "pass --policy and --policy-digest to confirm the recorded verdict"}
    changed = [field for field, value in (("base_commit", bound.base_commit), ("policy_digest", bound.digest))
               if latest.get(field) != value]
    if changed:
        return {"state": "stale", "head_commit": head_sha, "changed": changed,
                "detail": "the base or policy changed; import and check again"}
    state = latest.get("verdict")
    defect = _proof_defect(latest, bound) if state == "accepted_checks_passed" else None
    return {"state": "unverified" if defect else state, "head_commit": head_sha, "base_commit": bound.base_commit,
            "policy_digest": bound.digest, **history, **({"detail": defect} if defect else {})}


def _policy_arguments(parser) -> None:
    parser.add_argument("--policy", type=Path, help="the owner's acceptance policy JSON, outside the candidate tree")
    parser.add_argument("--policy-digest", help="SHA-256 of the policy file's exact bytes")


def add_cli(sub):
    external = sub.add_parser("external", help="import and verify a candidate another harness produced")
    actions = external.add_subparsers(dest="external_action", required=True)
    made = actions.add_parser("import", help="pin, scan and check one external candidate under a policy")
    made.add_argument("--repo", type=Path, required=True)
    made.add_argument("--base", required=True)
    made.add_argument("--head", required=True)
    _policy_arguments(made)
    made.add_argument("--source", default="", help="where the candidate came from, e.g. a pull request URL")
    made.add_argument("--claim", action="append", default=[], help="a claim received with it (recorded unverified)")
    shown = actions.add_parser("status", help="the latest verdict for this head under this policy")
    shown.add_argument("--repo", type=Path, required=True)
    shown.add_argument("--head", required=True)
    shown.add_argument("--base", help="defaults to the policy's base commit")
    _policy_arguments(shown)


def cli(args, out=None):
    import sys
    from . import paths
    out = out or sys.stdout
    try:
        if args.external_action == "status":
            result = status(args.repo, args.head, state_dir=paths.state_root(), policy=args.policy,
                            policy_digest=args.policy_digest, base=args.base)
        else:
            result = import_candidate(args.repo, base=args.base, head=args.head, policy=args.policy,
                                      policy_digest=args.policy_digest, state_dir=paths.state_root(),
                                      source=args.source, claims=args.claim)
    except ExternalCandidateError as exc:
        result = {"error": exc.code, "detail": exc.detail}
    except GitInspectionError as exc:
        result = {"error": "git_inspection_failed", "detail": exc.code}
    print(json.dumps(result, indent=2), file=out)
    if "error" in result:
        return 2
    return 0 if result.get("verdict", result.get("state")) == "accepted_checks_passed" else 1
