"""Policy-bound GitHub commit statuses and conservative protection coverage.

Publishing is opt-in. Provider and verifier failures never produce a pass;
protection only claims coverage when all observed enforcement has no gaps.
"""

from __future__ import annotations

import json
import subprocess
from urllib.parse import quote, urlsplit

CONTEXT = "agentos/acceptance"
STATES = {"accepted_checks_passed": ("success", "accepted"),
          "failed": ("failure", "failed"), "unverified": ("failure", "failed"),
          "not_imported": ("pending", "pending"), "stale": ("pending", "pending"),
          "verifier_unavailable": ("pending", "pending"), "no_checks": ("error", "unsupported")}
TOKEN_PERMISSIONS = ["Commit statuses: write (publish)", "Administration: read (classic protection)",
                     "Contents: read (effective branch rules)"]


def _gh(args, *, runner=subprocess.run):
    try:
        result = runner(["gh", *args], capture_output=True, text=True, timeout=60, check=False)
    except subprocess.TimeoutExpired:
        return "gh_timeout", ""
    except FileNotFoundError:
        return "gh_missing", ""
    except (OSError, subprocess.SubprocessError):
        return "gh_unavailable", ""
    return (None if result.returncode == 0 else "gh_failed"), result.stdout


def _read_api(endpoint, kind, runner):
    reason, output = _gh(["api", endpoint], runner=runner)
    if reason:
        return kind(), reason
    try:
        data = json.loads(output)
    except (ValueError, TypeError):
        return kind(), "gh_invalid_response"
    valid = isinstance(data, kind)
    if isinstance(data, list):
        valid = valid and all(isinstance(row, dict) for row in data)
    return (data, None) if valid else (kind(), "gh_invalid_response")


def _https(url):
    try:
        parsed = urlsplit(url or "")
        return bool(parsed.scheme == "https" and parsed.hostname and not parsed.username
                    and not any(ord(char) <= 32 for char in url))
    except ValueError:
        return False


def status_payload(verdict: dict, *, target_url=None) -> dict:
    verdict_state = verdict.get("state") or verdict.get("verdict")
    state, category = STATES.get(verdict_state, ("error", "unsupported"))
    digest = str(verdict.get("policy_digest") or "").removeprefix("sha256:")
    description = f"{category}" + (f"; policy {digest[:12]}" if digest else "") + f": {verdict_state or 'unknown'}"
    return {"state": state, "context": CONTEXT, "description": description[:140],
            **({"target_url": target_url} if _https(target_url) else {})}


def _classic_check_binding(data):
    checks = data.get("required_status_checks") or {}
    rows = checks.get("checks") or []
    required = CONTEXT in (checks.get("contexts") or []) or any(row.get("context") == CONTEXT for row in rows)
    pinned = any(row.get("context") == CONTEXT and row.get("app_id", -1) not in (None, -1) for row in rows)
    return checks, required, pinned


def _classic_gaps(data):
    checks, required, pinned = _classic_check_binding(data)
    admins = bool((data.get("enforce_admins") or {}).get("enabled"))
    force = bool((data.get("allow_force_pushes") or {}).get("enabled"))
    bypass = (data.get("required_pull_request_reviews") or {}).get("bypass_pull_request_allowances") or {}
    conditions = [(not admins, "admins_not_enforced: administrators can bypass protection"),
                  (force, "force_pushes_allowed"),
                  (not checks.get("strict"), "base_not_strict: an updated base can reuse an old status"),
                  (required and not pinned, "status_source_unpinned: another writer can publish this context"),
                  (any(bypass.values()), "pull_request_bypass_actors: exempt actors can push directly")]
    return required, admins, force, [gap for applies, gap in conditions if applies]


def _rules_require(rules):
    return any(check.get("context") == CONTEXT for rule in rules
               if rule.get("type") == "required_status_checks"
               for check in (rule.get("parameters") or {}).get("required_status_checks", []))


def protection(slug: str, branch: str, *, runner=subprocess.run) -> dict:
    branch = quote(branch, safe="")
    data, classic_error = _read_api(f"repos/{slug}/branches/{branch}/protection", dict, runner)
    rules, rules_error = _read_api(f"repos/{slug}/rules/branches/{branch}", list, runner)
    try:
        required, admins, force, gaps = _classic_gaps(data) if data else (False, False, False, [])
        rules_required = _rules_require(rules)
    except (AttributeError, TypeError):
        required, admins, force, gaps = False, False, False, ["gh_invalid_response"]
        rules_required = False
    for label, error in (("classic_protection_unavailable", classic_error), ("rules_unavailable", rules_error)):
        if error:
            gaps.append(f"{label}: {error}")
    if rules:
        gaps.append("ruleset_bypass_actors_unobserved: effective branch rules omit bypass actors")
    if not (required or rules_required):
        gaps.append(f"acceptance_not_required: {CONTEXT} is not a required status check")
    return {"protected": bool(data or rules), "required": required or rules_required,
            "classic_required": required, "ruleset_required": rules_required,
            "admins_enforced": admins, "force_pushes": force, "blocks_release": bool(required and not gaps),
            "gaps": gaps, "token": "<redacted>", "token_permissions": TOKEN_PERMISSIONS,
            "note": "Direct pushes by exempt actors bypass any status. Unreadable protection proves no blocking."}


def _publish_unavailable(payload, reason):
    return {"posted": False, "reason": reason, "payload": {
        **payload, "state": "pending", "description": f"pending: {reason}; {payload['description']}"[:140]}}


def _same_latest(rows, payload):
    latest = next((row for row in rows if row.get("context") == CONTEXT), None)
    return latest and all(latest.get(key) == payload.get(key) for key in ("state", "description", "target_url"))


def publish(slug: str, sha: str, payload: dict, *, post=False, runner=subprocess.run) -> dict:
    """Post once; only state, description AND evidence URL equality deduplicates."""
    payload = dict(payload)
    if not _https(payload.get("target_url")):
        payload.pop("target_url", None)
        if payload["state"] == "success":
            payload = _publish_unavailable(payload, "evidence_url_required")["payload"]
    rows, reason = _read_api(f"repos/{slug}/commits/{sha}/statuses", list, runner)
    if reason:
        return _publish_unavailable(payload, reason)
    if _same_latest(rows, payload):
        return {"posted": False, "reason": "duplicate", "payload": payload}
    if not post:
        return {"posted": False, "reason": "dry run (pass post=True to publish)", "payload": payload}
    args = ["api", "-X", "POST", f"repos/{slug}/statuses/{sha}"]
    for key, value in payload.items():
        args += ["-f", f"{key}={value}"]
    reason, _ = _gh(args, runner=runner)
    if reason:
        return _publish_unavailable(payload, reason)
    return {"posted": True, "reason": "posted", "payload": payload}


def add_cli(sub):
    acceptance = sub.add_parser("acceptance-check", help="Agent OS acceptance as a GitHub status")
    actions = acceptance.add_subparsers(dest="acceptance_action", required=True)
    covered = actions.add_parser("protection", help="does a failed acceptance block this branch?")
    covered.add_argument("--repository", required=True, help="owner/name")
    covered.add_argument("--branch", default="main")
    shown = actions.add_parser("publish", help="report the verdict for one head (dry run unless --post)")
    shown.add_argument("--repository", required=True, help="owner/name")
    shown.add_argument("--repo", required=True, help="local checkout that holds the head")
    shown.add_argument("--head", required=True)
    shown.add_argument("--policy", help="owner's policy JSON outside the checkout")
    shown.add_argument("--policy-digest", help="SHA-256 of the policy's exact bytes")
    shown.add_argument("--base", help="expected base commit")
    shown.add_argument("--evidence-url", help="https evidence view for this acceptance")
    shown.add_argument("--post", action="store_true")


def _candidate_verdict(args):
    from . import paths
    try:
        from .external_candidate import status
        verdict = status(args.repo, args.head, state_dir=paths.state_root(), policy=args.policy,
                         policy_digest=args.policy_digest, base=args.base)
        if not isinstance(verdict, dict) or not verdict.get("head_commit"):
            raise ValueError("invalid verifier response")
        if not args.policy or not args.policy_digest:
            verdict = {**verdict, "state": "unverified", "reason": "policy_required"}
        return verdict
    except Exception:
        # No exception details: verifier failures can contain local paths or credentials.
        return {"state": "verifier_unavailable", "head_commit": args.head, "reason": "verifier_unavailable"}


def cli(args, out=None):
    import sys
    out = out or sys.stdout
    if args.acceptance_action == "protection":
        result = protection(args.repository, args.branch)
    else:
        verdict = _candidate_verdict(args)
        verdict.setdefault("policy_digest", args.policy_digest)
        result = publish(args.repository, verdict.get("head_commit", args.head),
                         status_payload(verdict, target_url=args.evidence_url), post=args.post)
        result["verdict"] = verdict
    print(json.dumps(result, indent=2), file=out)
    return 0
