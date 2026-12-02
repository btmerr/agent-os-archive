"""Signed release evidence for one deployment (roadmap E21).

``agentos release evidence`` binds what was deployed to what was accepted:

- descent: the deployed commit is the accepted candidate or descends from it
  (``git merge-base --is-ancestor``);
- feature probes: each requested HTTP check is run against the deployment
  and its status and expected text are recorded;
- owner acceptance: who accepted which candidate, when;
- rollback: the commit a rollback returns to, that it is an ancestor of the
  deployment, and the plain statement that rolling code back does not
  restore external data, which needs its own compensation steps.

The record is signed with the installation's audit key (agentos/audit_package)
and verifies offline with ``agentos audit verify``.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

SCHEMA = "agentos.release-evidence.v3"
DATA_NOTE = ("Rolling back code does not restore external data: database rows, sent messages, "
             "provider resources and published artifacts need their own compensation steps.")


def is_ancestor(repo, older: str, newer: str) -> bool:
    result = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", older, newer],
                            capture_output=True, timeout=60, check=False)
    return result.returncode == 0


def probe(url: str, expect: str = "", *, timeout: float = 10.0, opener=urllib.request.urlopen) -> dict:
    """One feature probe: an HTTP GET whose status is 200 and whose body holds ``expect``."""
    try:
        with opener(url, timeout=timeout) as response:
            status, body = response.status, response.read(65536).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        status, body = exc.code, ""
    except (urllib.error.URLError, OSError) as exc:
        return {"url": url, "ok": False, "status": None, "detail": type(exc).__name__}
    ok = status == 200 and (not expect or expect in body)
    return {"url": url, "ok": ok, "status": status, "expected": expect or None,
            **({} if ok else {"detail": "unexpected status" if status != 200 else "expected text missing"})}


def owner_acceptance(graph, node_id, accepted):
    """Read the owner's immutable acceptance of this exact resolved candidate."""
    node = graph.get(node_id)
    payload = node.payload if node else {}
    binding = payload.get("binding")
    row = {"node_id": node_id, "ok": False, "accepted_by": payload.get("actor"),
           "at": payload.get("at"), "candidate": binding.get("candidate_head")
           if isinstance(binding, dict) else None, "mission_id": payload.get("mission_id")}
    if node is None:
        row["reason"] = "acceptance node is missing"
    elif node.type != "Event" or payload.get("kind") != "outcome.accepted":
        row["reason"] = "acceptance node is not an outcome.accepted Event"
    elif row["candidate"] != accepted:
        row["reason"] = "acceptance candidate differs from --accepted"
    else:
        row["ok"] = True
    return row


def build_checks(graph, mission_id):
    """Return live Build obligations, decoding probes stored as JSON text."""
    mission = graph.get(mission_id) if mission_id else None
    if mission is None or mission.type != "Mission":
        return [{"criterion": None, "probe": None, "reason": "acceptance Build is missing"}]
    rows = []
    for obligation in mission.payload.get("criterion_obligations") or []:
        if not isinstance(obligation, dict) or obligation.get("required_proof_type") != "live":
            continue
        row = json.loads(json.dumps(obligation))
        if isinstance(row.get("probe"), str):
            try:
                row["probe"] = json.loads(row["probe"])
            except ValueError:
                row["reason"] = "invalid probe JSON"
        rows.append(row)
    return rows


def _matches_json(body, paths):
    document = json.loads(body)
    for path, expected in paths.items():
        value = document
        try:
            for part in path.split("."):
                value = value[int(part)] if isinstance(value, list) else value[part]
        except (KeyError, IndexError, TypeError, ValueError):
            return False
        if type(value) is not type(expected) or value != expected:
            return False
    return True


def _build_probe(check, base_url, opener):
    from .live_proof import validate_live_probe
    row = {"source": "build", "criterion": check.get("criterion"), "probe": check.get("probe"),
           "url": None, "status": None, "ok": False}
    try:
        _require(not check.get("reason"), check.get("reason"))
        problems = validate_live_probe(row["probe"])
        _require(not problems, "; ".join(problems))
        _require(_http_url(base_url), "Build check requires an HTTP base URL")
        row["url"] = base_url.rstrip("/") + row["probe"]["path"]
        with opener(row["url"], timeout=10) as response:
            row["status"] = response.status
            body = response.read(1_048_577).decode("utf-8")
        expect = row["probe"]["expect"]
        _require(row["status"] == expect["status"], "unexpected status")
        _require(not expect.get("body_contains") or expect["body_contains"] in body, "expected text missing")
        _require(not expect.get("json_path") or _matches_json(body, expect["json_path"]), "JSON path mismatch")
        row["ok"] = True
    except (OSError, ValueError, UnicodeError) as exc:
        if isinstance(exc, urllib.error.HTTPError):
            row["status"] = exc.code
        row["reason"] = str(exc) or type(exc).__name__
    return row


def _record(repo, *, accepted: str, deployed: str, acceptance: dict, probes=(), checks=(),
             base_url=None, rollback_to=None, opener=urllib.request.urlopen, now=None) -> dict:
    descends = is_ancestor(repo, accepted, deployed)
    results = [probe(url, expect, opener=opener) for url, expect in probes]
    results.extend(_build_probe(check, base_url, opener) for check in checks)
    rollback = None
    if rollback_to:
        rollback = {"to": rollback_to, "ancestor_of_deployed": is_ancestor(repo, rollback_to, deployed),
                    "data": DATA_NOTE}
    record = {"schema": SCHEMA, "recorded_at": time.time() if now is None else now,
              "accepted_candidate": accepted, "deployed_commit": deployed,
              "descends_from_accepted": descends, "probes": results,
              "owner_acceptance": dict(acceptance), "rollback": rollback}
    record["ok"] = (descends and all(row["ok"] for row in results)
                    and acceptance.get("ok") is True
                    and (rollback is None or rollback["ancestor_of_deployed"]))
    return record


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _http_url(value):
    parsed = urllib.parse.urlsplit(value if isinstance(value, str) else "")
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _strings(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def validate_destination(profile):
    """Qualify a destination structurally, without making network requests."""
    _require(isinstance(profile, dict), "destination must be an object")
    _require(isinstance(profile.get("name"), str) and profile["name"].strip(), "name is required")
    kind = profile.get("kind")
    _require(kind in ("http_version", "static_files"), "unqualified destination kind")
    rollback = profile.get("rollback")
    _require(isinstance(rollback, dict), "rollback compensation list is required")
    _require(_strings(rollback.get("compensation")), "rollback compensation must be a list of strings")
    if "rehearsal" in rollback:
        argv = rollback["rehearsal"]
        _require(_strings(argv) and bool(argv) and all(argv), "rehearsal must be a nonempty argv list")
    probes = profile.get("probes")
    _require(isinstance(probes, list), "probes must be a list")
    for row in probes:
        _require(isinstance(row, dict), "probe must be an object")
        _require(_http_url(row.get("url")) and isinstance(row.get("expect"), str), "invalid probe url or expect")
    _validate_identity_profile(profile, kind)
    return profile


def _validate_identity_profile(profile, kind):
    if kind == "http_version":
        _require(_http_url(profile.get("version_url")), "version_url must be an HTTP URL")
        _require(isinstance(profile.get("commit_field"), str) and bool(profile["commit_field"]), "commit_field is required")
        return
    url, files = profile.get("url"), profile.get("files")
    _require(_http_url(url) and url.endswith("/") and not urllib.parse.urlsplit(url).query,
             "static url must end in / without a query")
    _require(_strings(files) and bool(files), "files must be a nonempty list")
    for name in files:
        _require(re.fullmatch(r"[A-Za-z0-9_.-]+", name) and name not in (".", ".."), "files must be plain asset names")


def load_destination(path):
    return validate_destination(json.loads(Path(path).read_text(encoding="utf-8")))


def _commit(repo, value):
    _require(isinstance(value, str) and bool(value), "identity commit is missing")
    result = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--end-of-options", value + "^{commit}"],
                            capture_output=True, text=True, timeout=60, check=False)
    _require(result.returncode == 0, "identity commit does not resolve in repository: " + value)
    return result.stdout.strip()


def _fetch(url, opener):
    with opener(url, timeout=10) as response:
        _require(response.status == 200, "unexpected HTTP status")
        return response.read()


def _static_file(repo, commit, url, name, opener):
    row = {"file": name, "ok": False}
    try:
        expected = subprocess.run(["git", "-C", str(repo), "show", f"{commit}:{name}"],
                                  capture_output=True, timeout=60, check=True).stdout
        row.update(expected_sha256=hashlib.sha256(expected).hexdigest(),
                   observed_sha256=hashlib.sha256(_fetch(url + name, opener)).hexdigest())
        row["ok"] = row["expected_sha256"] == row["observed_sha256"]
        if not row["ok"]:
            row["reason"] = "asset SHA-256 mismatch: " + name
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        row["reason"] = f"asset {name}: {exc}"
    return row


def _identity(repo, profile, deployed, accepted, opener):
    row = {"ok": False, "kind": profile["kind"], "observed_commit": None}
    try:
        if profile["kind"] == "http_version":
            reported = json.loads(_fetch(profile["version_url"], opener))[profile["commit_field"]]
            row["reported_commit"] = reported
            commit = _commit(repo, reported)
        else:
            commit = _commit(repo, deployed or accepted)
            row["files"] = [_static_file(repo, commit, profile["url"], name, opener) for name in profile["files"]]
        row["observed_commit"] = commit
        failures = [item["reason"] for item in row.get("files", []) if not item["ok"]]
        _require(not failures, "; ".join(failures))
        _require(deployed is None or _commit(repo, deployed) == commit, "identity differs from --deployed")
        row["ok"] = True
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        row["reason"] = "identity: " + str(exc)
    return row


def rehearse(repo, rollback_to, argv, *, timeout=60):
    """Run the declared argv at the rollback commit; always unregister the worktree."""
    row = {"argv": argv, "to": rollback_to, "exit_code": None, "ok": False}
    with tempfile.TemporaryDirectory(prefix="agentos-rollback-") as directory:
        worktree = str(Path(directory) / "worktree")
        try:
            commit = _commit(repo, rollback_to)
            subprocess.run(["git", "-C", str(repo), "worktree", "add", "--detach", worktree, commit],
                           capture_output=True, timeout=60, check=True)
            result = subprocess.run(argv, cwd=worktree, capture_output=True, timeout=timeout, check=False)
            row.update(exit_code=result.returncode, ok=result.returncode == 0)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            row["reason"] = type(exc).__name__ + ": " + str(exc)
        finally:
            removed = subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", worktree],
                                     capture_output=True, timeout=60, check=False)
            if Path(worktree).exists() and removed.returncode:
                row.update(ok=False, reason="could not remove rehearsal worktree")
    return row


def evidence(repo, *, accepted: str, graph, acceptance: str, deployed=None, probes=(), rollback_to=None,
             destination=None, base_url=None, opener=urllib.request.urlopen, now=None) -> dict:
    accepted = _commit(repo, accepted)
    acceptance = owner_acceptance(graph, acceptance, accepted)
    checks = build_checks(graph, acceptance["mission_id"])
    if base_url is None and destination is not None:
        parsed = urllib.parse.urlsplit(destination.get("version_url") or destination.get("url") or "")
        base_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
    options = dict(accepted=accepted, deployed=deployed, acceptance=acceptance, probes=probes,
                   checks=checks, base_url=base_url, rollback_to=rollback_to, opener=opener, now=now)
    if destination is None:
        _require(deployed is not None, "--deployed is required without --destination")
        return _record(repo, **options)
    profile = validate_destination(destination)
    identity = _identity(repo, profile, deployed, accepted, opener)
    options.update(deployed=identity["observed_commit"] or "",
                   probes=[*probes, *((p["url"], p["expect"]) for p in profile["probes"])])
    record = _record(repo, **options)
    rollback = profile["rollback"]
    rehearsal = rehearse(repo, rollback_to, rollback["rehearsal"]) if "rehearsal" in rollback else None
    record.update(destination=profile, identity=identity, rehearsal=rehearsal)
    record["rollback"] = {**(record["rollback"] or {}), "data": DATA_NOTE, "compensation": rollback["compensation"]}
    record["ok"] = record["ok"] and identity["ok"] and (rehearsal is None or rehearsal["ok"])
    return record


def write_signed(record: dict, out_dir, *, state_dir) -> dict:
    """Write the record and sign it like an audit package."""
    from .audit_package import _canonical, _write_package, signing_key
    extra = {"mission_id": record["owner_acceptance"].get("mission_id"),
             "signer": record["owner_acceptance"].get("accepted_by"),
             "created_at": record["recorded_at"], "required_records": [], "present_records": [],
             "approver": record["owner_acceptance"].get("accepted_by"), "redacted": False,
             "release": {"deployed_commit": record["deployed_commit"], "ok": record["ok"]}}
    return _write_package(out_dir, {"release-evidence.json": _canonical(record)}, extra, signing_key(state_dir))


def add_cli(sub):
    release = sub.add_parser("release", help="signed evidence that a deployment matches its accepted candidate")
    actions = release.add_subparsers(dest="release_action", required=True)
    qualified = actions.add_parser("qualify", help="qualify a destination profile without network access")
    qualified.add_argument("--destination", type=Path, required=True)
    made = actions.add_parser("evidence", help="record descent, probes, acceptance and rollback")
    made.add_argument("--repo", type=Path, required=True)
    made.add_argument("--accepted", required=True, help="the accepted candidate commit")
    made.add_argument("--deployed", help="cross-check the observed commit (required without --destination)")
    made.add_argument("--destination", type=Path, help="qualified destination profile JSON")
    made.add_argument("--acceptance", required=True, metavar="NODE_ID", help="recorded outcome.accepted Event")
    made.add_argument("--base-url", help="deployment base URL for the accepted Build's live checks")
    made.add_argument("--probe", action="append", default=[], metavar="URL[|TEXT]",
                      help="GET this URL; require 200 and, when given after |, this text")
    made.add_argument("--rollback-to", help="the commit a rollback returns to")
    made.add_argument("--out", type=Path, required=True)


def cli(args, out=None):
    import sys
    from . import paths
    out = out or sys.stdout
    try:
        destination = load_destination(args.destination) if args.destination else None
    except (OSError, ValueError) as exc:
        print(json.dumps({"qualified": False, "reason": str(exc)}), file=out)
        return 1
    if args.release_action == "qualify":
        print(json.dumps({"qualified": True, "reason": "qualified destination profile"}), file=out)
        return 0
    if destination is None and args.deployed is None:
        print(json.dumps({"ok": False, "reason": "--deployed is required without --destination"}), file=out)
        return 1
    return _cli_evidence(args, destination, out, paths.state_root())


def _cli_evidence(args, destination, out, state_dir):
    from .paths import state_root
    from .storage.runtime import open_graph
    probes = [tuple(item.split("|", 1)) if "|" in item else (item, "") for item in args.probe]
    graph = open_graph(state_root())
    try:
        record = evidence(args.repo, accepted=args.accepted, deployed=args.deployed, graph=graph,
                          acceptance=args.acceptance, base_url=args.base_url,
                          probes=probes, rollback_to=args.rollback_to, destination=destination)
    finally:
        graph.close()
    write_signed(record, args.out, state_dir=state_dir)
    print(json.dumps({"ok": record["ok"], "out": str(args.out),
                      "descends_from_accepted": record["descends_from_accepted"],
                      "probes": [(row["url"], row["ok"]) for row in record["probes"]]}, indent=2), file=out)
    return 0 if record["ok"] else 1
