"""Pinned dependencies with known advisories, judged at the exact candidate (roadmap C13).

An OSV advisory file (a list of records, or osv-scanner's JSON output) is
matched against the exact PyPI and npm pins that ``git show`` reads at the
candidate head. Only an advisory's explicit ``affected[].versions`` list
counts; no version range is interpreted. Each match is a finding that names
the head and carries a reachability judgement over the head's tracked Python
files: reachable when the module or symbol the advisory lists under
``affected[].ecosystem_specific.imports`` is imported or used (with the
file:line lines), not_reachable when nothing matches (with the files
searched), and unknown with the reason when the advisory lists no imports or
the head cannot be read. The evidence is the SHA-256 of ecosystem, name and
version, so a retest can prove the vulnerable pin is gone. Nothing is
fetched, installed or executed.
"""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess

from .security_findings import _git, coverage, fingerprint, pinned_npm, pinned_python

#: OSV database_specific.severity labels; a missing or unrecognized label counts as high.
SEVERITY = {"CRITICAL": "critical", "HIGH": "high", "MODERATE": "medium", "MEDIUM": "medium", "LOW": "low"}
RANK = ("low", "medium", "high", "critical")
MANIFEST = re.compile(r"(?:^|/)(?:pyproject\.toml|requirements[^/]*\.txt|package\.json)$")
#: Paths listed per reachability judgement; the full count is always recorded.
MAX_LISTED = 50


def canonical_name(ecosystem, name):
    """PyPI names compare as PEP 503 normalizes them; npm names are exact."""
    return re.sub(r"[-_.]+", "-", name).lower() if ecosystem == "pypi" else name


def evidence_sha256(ecosystem, name, version):
    return hashlib.sha256(f"{ecosystem}\0{name}\0{version}".encode()).hexdigest()


def pins(root, head):
    """(ecosystem, name, version, path, line) for every exact pin tracked at ``head``."""
    rows = []
    for path in _git(root, "ls-tree", "-r", "--name-only", "-z", head).split("\0"):
        if MANIFEST.search(path) and "node_modules/" not in path:
            text = _git(root, "show", f"{head}:{path}")
            parsed = pinned_npm(text) if path.endswith(".json") else pinned_python(text)
            rows += [(ecosystem, canonical_name(ecosystem, name), version, path, line)
                     for ecosystem, name, version, line in parsed]
    return rows


def pin_evidence(root, head):
    """The evidence hash of every pin at ``head``; a fixed finding's hash is absent."""
    return {evidence_sha256(*pin[:3]) for pin in pins(root, head)}


def load_advisories(path):
    """OSV records from a list of records or osv-scanner ``--format json`` output, one per id."""
    data = json.loads(Path(path).read_text())
    try:
        records = (data if isinstance(data, list) else [
            vulnerability for result in data["results"] or [] for package in result.get("packages") or []
            for vulnerability in package.get("vulnerabilities") or []])
    except (AttributeError, KeyError, TypeError):
        raise ValueError("security.advisories_invalid") from None
    if not all(isinstance(record, dict) and isinstance(record.get("id"), str) for record in records):
        raise ValueError("security.advisories_invalid")
    return list({record["id"]: record for record in records}.values())


def _affected(record, ecosystem, name, version):
    """The record's affected entries that list this exact pinned version."""
    matched = []
    for entry in record.get("affected") or []:
        package = entry.get("package") if isinstance(entry, dict) else None
        if (isinstance(package, dict) and str(package.get("ecosystem", "")).lower() == ecosystem
                and canonical_name(ecosystem, str(package.get("name", ""))) == name
                and isinstance(entry.get("versions"), list) and version in entry["versions"]):
            matched.append(entry)
    return matched


def severity(record, matched):
    labels = [source["database_specific"].get("severity") for source in [*matched, record]
              if isinstance(source.get("database_specific"), dict)]
    found = [SEVERITY.get(str(label).upper(), "high") for label in labels if label]
    return max(found, key=RANK.index) if found else "high"


def _imports(matched):
    """(module path, symbols) the matched entries name as the vulnerable code."""
    listed = []
    for entry in matched:
        specific = entry.get("ecosystem_specific")
        for item in (specific.get("imports") or []) if isinstance(specific, dict) else []:
            if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"].strip():
                listed.append((item["path"].strip(), tuple(str(s) for s in item.get("symbols") or [])))
    return list(dict.fromkeys(listed))


def python_sources(root, head):
    """{path: text} for every tracked ``.py`` file at ``head``, read in one ``git cat-file`` batch."""
    paths = [path for path in _git(root, "ls-tree", "-r", "--name-only", "-z", head).split("\0")
             if path.endswith(".py") and "\n" not in path]
    batch = subprocess.run(["git", "-C", str(root), "cat-file", "--batch"],
                           input="".join(f"{head}:{path}\n" for path in paths).encode(),
                           capture_output=True, timeout=120, check=True).stdout
    sources, offset = {}, 0
    for path in paths:
        end = batch.index(b"\n", offset)
        header, offset = batch[offset:end].split(), end + 1
        if len(header) == 3 and header[1] == b"blob":
            size = int(header[2])
            sources[path] = batch[offset:offset + size].decode("utf-8", errors="replace")
            offset += size + 1
    return sources


def _wanted(name, target, symbols, *, module):
    """Whether a dotted name is the advisory's module (an import) or one of its symbols."""
    if name == target:
        return module or not symbols
    if not name.startswith(target + "."):
        return False
    return not symbols or name[len(target) + 1:].split(".")[0] in symbols


def _dotted(node, bound):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name) and node.id in bound:
        return ".".join([bound[node.id], *reversed(parts)])
    return None


def _matching_lines(tree, target, symbols):
    """Lines that import the advisory's module or symbol, or use a symbol through an import."""
    bound, lines = {}, set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                bound[alias.asname or top] = alias.name if alias.asname else top
                if _wanted(alias.name, target, symbols, module=True):
                    lines.add(node.lineno)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for alias in node.names:
                if alias.name == "*":
                    if node.module == target or _wanted(node.module, target, symbols, module=False):
                        lines.add(node.lineno)
                    continue
                full = f"{node.module}.{alias.name}"
                bound[alias.asname or alias.name] = full
                if _wanted(full, target, symbols, module=True):
                    lines.add(node.lineno)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Attribute, ast.Name)):
            name = _dotted(node, bound)
            if name and _wanted(name, target, symbols, module=False):
                lines.add(node.lineno)
    return lines


def reachability(head, ecosystem, imports, sources):
    """reachable, not_reachable or unknown for one finding at ``head``, always with its grounds.

    ``sources`` is ``python_sources`` at the head, or the exception that
    reading it raised.
    """
    if not imports:
        return {"status": "unknown", "candidate": head,
                "reason": "the advisory lists no affected imports, so reachability cannot be judged"}
    if ecosystem != "pypi":
        return {"status": "unknown", "candidate": head,
                "reason": f"reachability is checked over Python files only, not {ecosystem} code"}
    if isinstance(sources, Exception):
        return {"status": "unknown", "candidate": head,
                "reason": f"the head's Python files could not be read ({type(sources).__name__})"}
    evidence, unparsed = [], []
    for path, text in sorted(sources.items()):
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            unparsed.append(path)
            continue
        found = set().union(*(_matching_lines(tree, target, symbols) for target, symbols in imports))
        source = re.split(r"\r\n|\r|\n", text)
        evidence += [f"{path}:{line}: {source[line - 1].strip()}" for line in sorted(found)]
    listed = [{"path": target, "symbols": list(symbols)} for target, symbols in imports]
    if evidence:
        return {"status": "reachable", "candidate": head, "imports": listed,
                "evidence": evidence[:MAX_LISTED], "evidence_count": len(evidence)}
    if unparsed:
        return {"status": "unknown", "candidate": head, "imports": listed,
                "reason": f"{len(unparsed)} tracked Python files could not be parsed",
                "unparsed": unparsed[:MAX_LISTED]}
    searched = sorted(sources)
    return {"status": "not_reachable", "candidate": head, "imports": listed,
            "searched": searched[:MAX_LISTED], "searched_count": len(searched)}


def _uncovered(reason):
    return {"covered": False, "tool": "OSV advisories file", "reason": reason}


def assess(root, head, advisories=None, *, which=shutil.which, owner="repository owner"):
    """(exact head, findings, dependency coverage) for the pins at one candidate head."""
    try:
        candidate = _git(root, "rev-parse", "--verify", "--end-of-options", f"{head}^{{commit}}").strip()
        pinned = pins(root, candidate)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return None, [], _uncovered(f"the head's pins could not be read ({type(exc).__name__})")
    if advisories is None:
        return candidate, [], coverage(which)["dependencies"]
    try:
        records = load_advisories(advisories)
    except (OSError, ValueError) as exc:
        return candidate, [], _uncovered(f"the advisories file could not be read ({type(exc).__name__})")
    findings, sources = {}, None
    for ecosystem, name, version, path, line in pinned:
        for record in records:
            matched = _affected(record, ecosystem, name, version)
            key = fingerprint(record["id"], f"{ecosystem}:{name}", version)
            if not matched or key in findings:
                continue
            imports = _imports(matched)
            if imports and ecosystem == "pypi" and sources is None:
                try:
                    sources = python_sources(root, candidate)
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    sources = exc
            findings[key] = {
                "scanner": "dependencies", "rule": record["id"], "severity": severity(record, matched),
                "path": path, "line": line, "revision": candidate,
                "package": {"ecosystem": ecosystem, "name": name, "version": version},
                "advisory": {"id": record["id"], "aliases": [str(a) for a in record.get("aliases") or []],
                             "summary": str(record.get("summary") or "")[:200]},
                "reachability": reachability(candidate, ecosystem, imports, sources),
                "evidence": {"sha256": evidence_sha256(ecosystem, name, version)},
                "fingerprint": key, "owner": owner, "disposition": "open"}
    return candidate, list(findings.values()), {
        "covered": True, "tool": "OSV advisories file", "source": str(advisories),
        "advisories": len(records), "pins": len(pinned)}
