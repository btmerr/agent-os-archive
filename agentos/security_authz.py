"""Authorization and data-access probes for declared disposable fixtures only.

The declaration and all executable files come from one resolved Git head,
never the working tree. Handlers run in a temporary copy in a timed Python
subprocess, without sockets or an HTTP client. Evidence identifies a probe,
not the returned records, so a repaired handler can be retested at a new head.
This is a fixture runner, not a sandbox for untrusted code.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile

from . import security_findings

DECLARATION = "security-fixture.json"
DEFAULT_TIMEOUT = 10
IDENTITY = ("id", "method", "path", "principal")
RUNNER = """
import contextlib
import importlib
import json
import os
import sys

entry, probe = json.load(sys.stdin)
sys.path.insert(0, os.getcwd())
module, function = entry.split(':')
with contextlib.redirect_stdout(sys.stderr):
    handler = getattr(importlib.import_module(module), function)
    status, records = handler(probe['principal'], probe['method'], probe['path'])
if type(status) is not int or not isinstance(records, list):
    raise ValueError('security.authz_response_invalid')
if not all(isinstance(record, dict) and 'owner' in record for record in records):
    raise ValueError('security.authz_response_invalid')
print(json.dumps(200 <= status < 300 and any(
    record['owner'] != probe['principal'] for record in records)))
"""


def _identity(probe):
    return json.dumps({key: probe[key] for key in IDENTITY}, sort_keys=True, separators=(",", ":"))


def _declaration(root, head):
    """Validate authorization before creating a directory or importing fixture code."""
    try:
        data = json.loads(security_findings._git(root, "show", f"{head}:{DECLARATION}"))
    except (ValueError, subprocess.CalledProcessError):
        raise ValueError("security.authz_target_not_fixture") from None
    if not isinstance(data, dict) or data.get("disposable") is not True:
        raise ValueError("security.authz_target_not_fixture")
    entry, probes = data.get("entry"), data.get("probes")
    if not isinstance(entry, str) or not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:[A-Za-z_]\w*", entry):
        raise ValueError("security.authz_fixture_invalid")
    if not isinstance(probes, list) or not probes:
        raise ValueError("security.authz_fixture_invalid")
    ids = set()
    for probe in probes:
        if (not isinstance(probe, dict) or probe.get("kind") not in ("authorization", "data_access")
                or not all(isinstance(probe.get(key), str) and probe[key].strip() for key in IDENTITY)
                or not probe["path"].startswith("/") or probe["path"].startswith("//")
                or probe["id"] in ids):
            raise ValueError("security.authz_fixture_invalid")
        ids.add(probe["id"])
    return entry, probes


def _copy_tree(root, head, destination):
    """Copy tracked blobs only; links and submodules cannot escape the fixture copy."""
    tree = security_findings._git(root, "ls-tree", "-rz", head)
    for item in tree.split("\0"):
        if not item:
            continue
        metadata, path = item.split("\t", 1)
        mode, kind, oid = metadata.split()
        target = destination / path
        if mode not in ("100644", "100755") or kind != "blob" or not target.is_relative_to(destination):
            raise ValueError("security.authz_fixture_invalid")
        target.parent.mkdir(parents=True, exist_ok=True)
        blob = subprocess.run(["git", "-C", str(root), "cat-file", "blob", oid],
                              capture_output=True, check=True, timeout=60).stdout
        target.write_bytes(blob)
        target.chmod(int(mode, 8) & 0o777)


def _assess(root, head, *, timeout=DEFAULT_TIMEOUT, required_sha=None):
    candidate = security_findings._git(root, "rev-parse", "--verify", "--end-of-options", f"{head}^{{commit}}").strip()
    entry, probes = _declaration(root, candidate)
    identities = {_identity(probe) for probe in probes}
    if required_sha is not None and required_sha not in {
            hashlib.sha256(identity.encode()).hexdigest() for identity in identities}:
        raise ValueError("security.authz_probe_missing")
    findings = []
    with tempfile.TemporaryDirectory(prefix="agentos-authz-") as directory:
        destination = Path(directory)
        _copy_tree(root, candidate, destination)
        module_path = destination.joinpath(*entry.split(":")[0].split("."))
        if not (module_path.with_suffix(".py").is_file() or (module_path / "__init__.py").is_file()):
            raise ValueError("security.authz_fixture_invalid")
        for probe in probes:
            result = subprocess.run(["python3", "-I", "-S", "-B", "-c", RUNNER], cwd=directory,
                                    input=json.dumps([entry, probe]), text=True, capture_output=True,
                                    check=True, timeout=timeout)
            failed = json.loads(result.stdout)
            if type(failed) is not bool:
                raise ValueError("security.authz_response_invalid")
            if failed:
                findings.append(security_findings.normalized(
                    "authz", "unauthorized-access", "high", probe["path"], 1, _identity(probe), candidate,
                    key="authz/unauthorized-access"))
    return candidate, findings


def failing_probe_hashes(root, head, *, required_sha=None):
    """Failing identities at a head; missing authorization or probe coverage raises."""
    _, findings = _assess(root, head, required_sha=required_sha)
    return {finding["evidence"]["sha256"] for finding in findings}


def check(root, head, *, state_dir=None, timeout=DEFAULT_TIMEOUT, now=None):
    """Run every declared probe, enter unauthorized reads, and return the common verdict."""
    candidate, findings = _assess(root, head, timeout=timeout)
    if state_dir is None:
        from . import paths
        state_dir = paths.state_root()
    Path(state_dir).mkdir(parents=True, exist_ok=True)
    security_findings._enter_findings(state_dir, findings, now)
    return {**security_findings.verdict(findings, {
        "authz": {"covered": True, "tool": "disposable fixture probes"}}), "candidate": candidate}
