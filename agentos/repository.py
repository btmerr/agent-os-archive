"""Deterministic, read-only repository policy observation."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from pathlib import Path


AGENT_OS_CANONICAL_ARGV = ["python3", "tools/release_gate.py", "--focused"]


def canonical_verification(root: Path, base_commit: str, slug: str | None) -> dict:
    """Resolve canonical verification from committed repository-owned files.

    Discovery never executes repository content.  Files are read from the
    observed commit with ``git show`` so dirty or newer checkout state cannot
    alter the digest-bound observation.
    """
    candidates = (
        "AGENTS.md", "CLAUDE.md", "README.md", "CONTRIBUTING.md",
        "Makefile", "pyproject.toml", "package.json",
    )

    def committed(path: str) -> str | None:
        result = subprocess.run(
            ["/usr/bin/git", "show", f"{base_commit}:{path}"], cwd=root,
            env={"PATH": "/usr/bin:/bin", "GIT_TERMINAL_PROMPT": "0"},
            capture_output=True, text=True, check=False,
        )
        return result.stdout if result.returncode == 0 else None

    # Explicit prose has authority over build-file inference.  Keep the
    # grammar deliberately narrow: one argv, no shell operators.
    patterns = (
        re.compile(r"(?im)(?:canonical (?:verification|test)(?: command| suite)?|verification command)\s*(?:is|exactly|:)?\s*`([^`\n]+)`"),
        re.compile(r"(?im)^\s*(?:verification|test)\s*(?:command)?\s*:\s*`?([^`\n]+)`?\s*$"),
    )
    for path in candidates[:4]:
        content = committed(path)
        if content is None:
            continue
        for pattern in patterns:
            match = pattern.search(content)
            if match:
                try:
                    argv = shlex.split(match.group(1).strip())
                except ValueError:
                    continue
                if argv and not any(token in match.group(1) for token in ("|", ";", "&&", "||", "<", ">")):
                    return {"argv": argv, "source": f"{path}@{base_commit}"}

    makefile = committed("Makefile")
    if makefile is not None:
        targets = {m.group(1) for m in re.finditer(r"(?m)^([A-Za-z0-9_.-]+)\s*:(?![=])", makefile)}
        for target in ("verify-fast", "verify", "test"):
            if target in targets:
                return {"argv": ["make", target], "source": f"Makefile:{target}@{base_commit}"}

    pyproject = committed("pyproject.toml") or ""
    if re.search(r"(?m)^\s*\[tool\.pytest", pyproject):
        return {"argv": ["python3", "-m", "pytest"], "source": f"pyproject.toml@{base_commit}"}

    package = committed("package.json") or ""
    try:
        manifest = json.loads(package) if package else {}
        scripts = manifest.get("scripts") or {}
    except (json.JSONDecodeError, AttributeError):
        scripts = {}
    if isinstance(scripts.get("test"), str):
        declaration = manifest.get("packageManager")
        runner = declaration.split("@", 1)[0] if isinstance(declaration, str) else None
        if runner not in ("pnpm", "yarn", "npm"):
            if committed("pnpm-lock.yaml") is not None:
                runner = "pnpm"
            elif committed("yarn.lock") is not None:
                runner = "yarn"
            else:
                runner = "npm"
        return {"argv": [runner, "test"], "source": f"package.json:scripts.test@{base_commit}"}

    if slug == "btmerr/agent-os-v1":
        return {"argv": list(AGENT_OS_CANONICAL_ARGV),
                "source": "agent-os-v1 fallback"}
    return {"argv": None, "source": None}


#: Bounds on the pre-observed digest. A digest is a hint that saves the
#: Oracle a round-trip, never an authority, so every dimension is capped:
#: an unbounded tree would simply move the token cost from the model's
#: shell output into our prompt without saving anything.
DIGEST_TREE_LIMIT = 200
DIGEST_README_LINES = 120
DIGEST_COMMIT_SUBJECTS = 5
_DIGEST_SKIP_PREFIXES = (
    ".git/", "node_modules/", ".venv/", "venv/", "dist/", "build/",
    "__pycache__/", ".mypy_cache/", ".pytest_cache/", "target/",
)
_MANIFESTS = (
    "pyproject.toml", "setup.py", "package.json", "Makefile", "Cargo.toml",
    "go.mod", "pom.xml", "build.gradle", "Gemfile",
)


def repository_digest(root: Path, base_commit: str, slug: str | None) -> dict:
    """Summarize the committed tree so planning need not go looking.

    Every field is read from ``base_commit`` with plumbing commands, so the
    digest describes exactly the tree a mission will be planned against and
    inherits the immutability the approval digest already depends on — a
    dirty or newer working tree cannot change it.

    The Oracle previously discovered all of this by running shell commands
    mid-turn, which cost 2-4 serialized model round-trips and tens of
    thousands of context tokens on a four-file repository (measured
    2026-08-01: 63-160s per planning job). Handing it over is strictly
    cheaper than paying a model to rediscover it.
    """
    def _git(*args: str) -> str | None:
        result = subprocess.run(
            ["/usr/bin/git", *args], cwd=root,
            env={"PATH": "/usr/bin:/bin", "GIT_TERMINAL_PROMPT": "0"},
            capture_output=True, text=True, check=False,
        )
        return result.stdout if result.returncode == 0 else None

    listing = _git("ls-tree", "-r", "--name-only", base_commit) or ""
    paths = [
        line for line in listing.splitlines()
        if line and not any(
            line.startswith(prefix) or f"/{prefix}" in line
            for prefix in _DIGEST_SKIP_PREFIXES
        )
    ]
    tree = sorted(paths)[:DIGEST_TREE_LIMIT]
    digest: dict = {
        "tree": tree,
        "tree_truncated": len(paths) > len(tree),
        "file_count": len(paths),
    }

    readme = None
    for name in ("README.md", "README.rst", "README"):
        if name in paths:
            readme = _git("show", f"{base_commit}:{name}")
            if readme is not None:
                digest["readme"] = {
                    "path": name,
                    "head": "\n".join(
                        readme.splitlines()[:DIGEST_README_LINES]),
                }
                break

    digest["manifests"] = [name for name in _MANIFESTS if name in paths]
    tests = [
        path for path in paths
        if "test" in Path(path).name.lower()
        or path.split("/", 1)[0] in ("tests", "test", "spec")
    ]
    digest["tests"] = {
        "count": len(tests),
        "sample": sorted(tests)[:20],
        "directories": sorted({
            path.split("/", 1)[0] for path in tests if "/" in path
        })[:10],
    }
    subjects = _git(
        "log", f"--max-count={DIGEST_COMMIT_SUBJECTS}", "--format=%s",
        base_commit) or ""
    digest["recent_commit_subjects"] = subjects.splitlines()
    return digest
