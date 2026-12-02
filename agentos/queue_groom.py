"""Deterministic, read-only matching for queued-Idea housekeeping.

Both the operator's ``fastlane groom`` report and recurring Driver
housekeeping consume this module.  It deliberately depends only on the
stdlib and accepts SQLite or caller-scoped records; deciding whether
to append a retirement remains a service-layer responsibility.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import PurePath
import re
import sqlite3
import subprocess
from typing import Callable


# R10 WP 3.3 landed: repository scoping keys off the caller-injected
# canonical repository identity resolver, not this raw stored value. The
# stored root is still read to find the payload's root and to fail open
# (fall back to the raw string) when the resolver cannot place it.
_RAW_REPOSITORY_ROOT_KEY = "repository_root"


def _repository_key(
    payload: dict,
    canonical_repository_identity: Callable[[str], str],
) -> str:
    """Return a deterministic key scoped by canonical repository identity.

    A missing or blank stored root keys as ``(False, None)``, matching the
    "manual only" rootless handling elsewhere in this module. A resolver
    failure on a present root FAILS CLOSED into the same manual-only tier,
    keyed by the raw root so distinct unresolvable roots never co-group:
    grooming must never automatically retire or suggest against an idea
    whose repository identity it could not actually establish.
    """
    root = payload.get(_RAW_REPOSITORY_ROOT_KEY)
    if not (isinstance(root, str) and root.strip()):
        return json.dumps(
            [False, None], sort_keys=True, separators=(",", ":"),
            ensure_ascii=False,
        )
    try:
        identity = canonical_repository_identity(root)
    except Exception:
        return json.dumps(
            [False, root], sort_keys=True, separators=(",", ":"),
            ensure_ascii=False,
        )
    return json.dumps(
        [True, identity], sort_keys=True, separators=(",", ":"),
        ensure_ascii=False,
    )


def _key_resolved(repository_key: str) -> bool:
    """Whether a repository key carries an actually resolved identity.

    Automatic groom actions (gate-repair retirement, delivery suggestions)
    require a resolved identity on both sides; manual-only keys — rootless
    ideas or roots whose canonical resolution failed — never participate,
    even when two such keys happen to compare equal.
    """
    try:
        return json.loads(repository_key)[0] is True
    except (ValueError, IndexError, TypeError):
        return False


def _valid_repository_root(payload: dict) -> bool:
    root = payload.get(_RAW_REPOSITORY_ROOT_KEY)
    return isinstance(root, str) and bool(root.strip())


def _components(
    ids: set[str], pairs: list[tuple[str, str]],
) -> dict[str, set[str]]:
    """Return deterministic undirected components for revision chains."""
    adjacent = {node_id: set() for node_id in ids}
    for left, right in pairs:
        if left in adjacent and right in adjacent:
            adjacent[left].add(right)
            adjacent[right].add(left)
    result: dict[str, set[str]] = {}
    unseen = set(ids)
    while unseen:
        root = min(unseen)
        pending, component = [root], set()
        while pending:
            current = pending.pop()
            if current in component:
                continue
            component.add(current)
            pending.extend(sorted(adjacent[current] - component, reverse=True))
        unseen -= component
        for node_id in component:
            result[node_id] = component
    return result


def groom_report(
    conn: sqlite3.Connection,
    *,
    canonical_repository_identity: Callable[[str], str],
) -> dict:
    """Build the backlog grooming projection from an open graph connection."""
    conn.row_factory = sqlite3.Row
    node_rows = conn.execute(
        "SELECT id,type,payload FROM nodes WHERE type IN "
        "('Idea','Conversation','Mission','Run','Receipt','PullRequest')"
    ).fetchall()
    nodes = {str(row["id"]): {
        "type": str(row["type"]), "payload": json.loads(row["payload"]),
    } for row in node_rows}
    edge_rows = conn.execute(
        "SELECT src,dst,type FROM edges WHERE kind='asserted' AND type IN "
        "('supersedes','derived_from','proposes','executed_as',"
        "'delivered_as','receipt_of') ORDER BY id"
    ).fetchall()
    edges = [(str(row["src"]), str(row["dst"]), str(row["type"]))
             for row in edge_rows]
    return groom_report_from_records(nodes, edges, canonical_repository_identity=canonical_repository_identity)


def groom_report_from_records(nodes, edges, *, canonical_repository_identity):
    """Run the shared matcher over one complete, caller-scoped observation."""
    idea_ids = {node_id for node_id, node in nodes.items()
                if node["type"] == "Idea"}
    repository_key_for = {
        node_id: _repository_key(
            nodes[node_id]["payload"], canonical_repository_identity)
        for node_id in idea_ids
    }
    idea_revisions = [(src, dst) for src, dst, kind in edges
                      if kind == "supersedes" and src in idea_ids
                      and dst in idea_ids
                      and repository_key_for[src] == repository_key_for[dst]]
    idea_component = _components(idea_ids, idea_revisions)

    incoming_supersedes = {dst for src, dst in idea_revisions}
    planned_ideas = {dst for src, dst, kind in edges
                     if kind == "derived_from" and dst in idea_ids
                     and nodes.get(src, {}).get("type") == "Conversation"}
    actionable = sorted(
        node_id for node_id in idea_ids
        if nodes[node_id]["payload"].get("status") == "queued"
        and node_id not in incoming_supersedes and node_id not in planned_ideas
    )

    lifecycle_by_root: dict[str, set[str]] = {}
    for node_id in idea_ids:
        component = idea_component[node_id]
        lifecycle_by_root.setdefault(min(component), component)
    heads_by_root = {
        root: sorted(node_id for node_id in component
                     if node_id not in incoming_supersedes)
        for root, component in lifecycle_by_root.items()
    }
    roots_by_root = {
        root: sorted(node_id for node_id in component
                     if not any(src == node_id and dst in component
                                for src, dst in idea_revisions))
        for root, component in lifecycle_by_root.items()
    }
    root_for = {node_id: min(component)
                for node_id, component in idea_component.items()}

    text_lifecycles: dict[tuple[str, str], set[str]] = {}
    for node_id in sorted(idea_ids):
        text = nodes[node_id]["payload"].get("text")
        if isinstance(text, str):
            match_key = (repository_key_for[node_id], text)
            text_lifecycles.setdefault(match_key, set()).add(root_for[node_id])

    def lifecycle_view(root: str) -> dict:
        return {
            "root_id": (roots_by_root[root][0]
                        if roots_by_root[root] else root),
            "head_ids": heads_by_root[root],
            "idea_ids": sorted(lifecycle_by_root[root]),
        }

    duplicates = []
    for repository_key, text in sorted(text_lifecycles):
        roots = sorted(text_lifecycles[(repository_key, text)])
        queued = sorted(node_id for node_id in actionable
                        if nodes[node_id]["payload"].get("text") == text
                        and repository_key_for[node_id] == repository_key)
        if queued and len(roots) > 1:
            duplicates.append({
                "text": text,
                "queued_idea_ids": queued,
                "matched_lifecycles": [lifecycle_view(root) for root in roots],
            })

    revision_pairs: dict[str, list[tuple[str, str]]] = {}
    for node_type in ("Conversation", "Mission"):
        typed = {node_id for node_id, node in nodes.items()
                 if node["type"] == node_type}
        revision_pairs[node_type] = [(src, dst) for src, dst, kind in edges
                                     if kind == "supersedes" and src in typed
                                     and dst in typed]
    conversation_component = _components(
        {node_id for node_id, node in nodes.items()
         if node["type"] == "Conversation"}, revision_pairs["Conversation"])
    mission_component = _components(
        {node_id for node_id, node in nodes.items()
         if node["type"] == "Mission"}, revision_pairs["Mission"])

    conversations_by_idea: dict[str, set[str]] = {}
    missions_by_conversation: dict[str, set[str]] = {}
    runs_by_mission: dict[str, set[str]] = {}
    prs_by_run: dict[str, set[str]] = {}
    receipts_by_target: dict[str, set[str]] = {}
    for src, dst, kind in edges:
        if (kind == "derived_from" and src in conversation_component
                and dst in idea_ids):
            conversations_by_idea.setdefault(dst, set()).update(
                conversation_component[src])
        elif (kind == "proposes" and src in conversation_component
              and dst in mission_component):
            for conversation_id in conversation_component[src]:
                missions_by_conversation.setdefault(
                    conversation_id, set()).update(mission_component[dst])
        elif (kind == "executed_as" and src in mission_component
              and nodes.get(dst, {}).get("type") == "Run"):
            for mission_id in mission_component[src]:
                runs_by_mission.setdefault(mission_id, set()).add(dst)
        elif (kind == "delivered_as"
              and nodes.get(src, {}).get("type") == "Run"
              and nodes.get(dst, {}).get("type") == "PullRequest"):
            prs_by_run.setdefault(src, set()).add(dst)
        elif (kind == "receipt_of"
              and nodes.get(src, {}).get("type") == "Receipt"):
            receipts_by_target.setdefault(dst, set()).add(src)

    merged = []
    for queued_id in actionable:
        text = nodes[queued_id]["payload"].get("text")
        match_key = (repository_key_for[queued_id], text)
        evidence = []
        for root in sorted(text_lifecycles.get(match_key, set())):
            for idea_id in sorted(lifecycle_by_root[root]):
                conversations = conversations_by_idea.get(idea_id, set())
                for conversation_id in sorted(conversations):
                    missions = missions_by_conversation.get(
                        conversation_id, set())
                    for mission_id in sorted(missions):
                        for run_id in sorted(
                                runs_by_mission.get(mission_id, set())):
                            receipt_ids = set(
                                receipts_by_target.get(run_id, set()))
                            for pr_id in prs_by_run.get(run_id, set()):
                                receipt_ids.update(
                                    receipts_by_target.get(pr_id, set()))
                            for receipt_id in sorted(receipt_ids):
                                payload = nodes[receipt_id]["payload"]
                                if payload.get("effect") != "merge":
                                    continue
                                item = {
                                    "matched_idea_lifecycle": lifecycle_view(
                                        root),
                                    "matched_idea_id": idea_id,
                                    "conversation_id": conversation_id,
                                    "mission_id": mission_id,
                                    "run_id": run_id,
                                    "merge_receipt_id": receipt_id,
                                }
                                if payload.get("sha"):
                                    item["merge_sha"] = payload["sha"]
                                evidence.append(item)
        if evidence:
            merged.append({
                "queued_idea_id": queued_id,
                "text": text,
                "evidence": evidence,
            })
    return {"duplicate_groups": duplicates, "already_merged": merged}


def completed_idea_matches(
    conn: sqlite3.Connection,
    *,
    canonical_repository_identity: Callable[[str], str],
) -> list[dict]:
    """Return one deterministic complete merge proof per actionable Idea.

    The manual report intentionally includes incomplete merge Receipts.  The
    automatic mutation path is narrower: a nonempty string SHA is mandatory,
    and only the lexicographically first complete evidence chain is selected.
    """
    conn.row_factory = sqlite3.Row
    valid_idea_ids = {
        str(row["id"])
        for row in conn.execute("SELECT id,payload FROM nodes WHERE type='Idea'")
        if _valid_repository_root(json.loads(row["payload"]))
    }
    report = groom_report(
        conn, canonical_repository_identity=canonical_repository_identity)
    return completed_matches_from_report(report, valid_idea_ids)


def completed_matches_from_report(report, valid_idea_ids):
    matches = []
    for finding in report["already_merged"]:
        if finding["queued_idea_id"] not in valid_idea_ids:
            continue
        complete = [
            evidence for evidence in finding["evidence"]
            if isinstance(evidence.get("merge_sha"), str)
            and evidence["merge_sha"].strip()
        ]
        if not complete:
            continue
        evidence = min(complete, key=lambda item: (
            item["matched_idea_lifecycle"]["root_id"],
            item["matched_idea_id"], item["conversation_id"],
            item["mission_id"], item["run_id"],
            item["merge_receipt_id"], item["merge_sha"],
        ))
        matches.append({
            "queued_idea_id": finding["queued_idea_id"],
            "text": finding["text"],
            "evidence": evidence,
        })
    return matches


# ---------------------------------------------------------------------------
# Extended groom pass: gate-repair obsolescence, delivery suggestions, and
# forked live heads.  Everything below stays deterministic, repository
# scoped, and read-only against the graph; repository observation goes
# through OriginMainProbe (or a test double with the same methods) and
# deciding whether to append a retirement or a suggestion remains a
# service-layer responsibility.
# ---------------------------------------------------------------------------

BRAIN_GATE_REPAIR_TAG = "brain-gate-repair"
#: The exact first-line text shape brain_gate.repair_idea_text emits.
GATE_REPAIR_TITLE_RE = re.compile(
    r"\ARepair exact-main gate failure at ([0-9a-f]{40})[ \t]*(?:\r?\n|\Z)")
RETIREMENT_SUGGESTION_KIND = "queue_groom_retirement"
RETIREMENT_BATCH_KIND = "queue_groom_retirement_batch"
#: Deterministic per-pass bound on repository probes; every check past the
#: bound is deferred, never guessed.
MAX_PROBES_PER_PASS = 40
#: Deterministic bound on how much origin/main history one idea-binding probe
#: scans.
LOG_SCAN_LIMIT = 200

_SHA_RE = re.compile(r"[0-9a-f]{40}")

# The second-resolution prefix of a graph utc_now() timestamp.  Delivery
# probes fail closed (ProbeUnavailable) on anything that does not match,
# because git's approxidate parser silently reads garbage as "now".
_QUEUE_TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")
#: Standalone conservative Python identifiers. CamelCase requires the
#: explicit backtick code formatting — bare prose CamelCase (GitHub,
#: LaunchAgent, TypeScript) is brand-noun territory whose git-grep
#: "presence" would flood the probe budget with spurious evidence. A
#: leading underscore is itself a strong code signal, so private
#: snake_case may appear bare. Extraction stays suggestion-grade; every
#: symbol must still prove present on origin/main.
#: Explicit top-level file mentions (no slash), bounded to known source
#: extensions; the lookbehind keeps path tails like queue_groom.py inside
#: agentos/queue_groom.py from double-extracting as top-level files.
_TOP_FILE_RE = re.compile(
    r"(?<![-\w/])([A-Za-z0-9_][A-Za-z0-9_-]*"
    r"\.(?:py|md|json|toml|ya?ml|sh|txt))\b")
#: Code-formatted standalone public snake_case identifiers (`plan_test_impact`).
#: The backticks are the explicitness signal; a bare common word never matches.
_BACKTICK_SNAKE_RE = re.compile(r"`([a-z0-9]+(?:_[a-z0-9]+)+)`")
_STANDALONE_CLASS_RE = re.compile(
    r"`([A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+)`")
_STANDALONE_PRIVATE_RE = re.compile(
    r"\b_[a-z0-9]+(?:_[a-z0-9]+)+\b")
_PR_REFERENCE_RE = re.compile(
    r"(?:\bPR\s*#|\bpull\s+request\s+#|/pull/)(\d+)", re.IGNORECASE)
_FILE_TOKEN_RE = re.compile(
    r"\b(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\."
    r"(?:py|json|md|sh|js|css|html|txt|yml|yaml|plist|swift)\b")
_TEST_MODULE_RE = re.compile(r"\btests\.test_[A-Za-z0-9_]+\b")
_MODULE_SYMBOL_RE = re.compile(r"\b[a-z_][a-z0-9_]*(?:\.[a-z_][a-z0-9_]*)+\b")
_CLASS_SYMBOL_RE = re.compile(r"\b[A-Z][A-Za-z0-9_]*\.[a-z_][A-Za-z0-9_]*\b")
_FILE_SUFFIXES = frozenset({
    "py", "json", "md", "sh", "js", "css", "html", "txt", "yml", "yaml",
    "plist", "swift",
})


class ProbeUnavailable(RuntimeError):
    """A repository observation could not be completed; defer, never guess."""


class _ProbeBudgetExhausted(Exception):
    """Internal control flow: the deterministic per-pass probe bound hit."""


class OriginMainProbe:
    """Read-only origin/main authority probes for one repository per pass.

    Mirrors the cat-file/git-grep authority checks of tools/operator.py
    audit: every read names the observed origin/main commit explicitly and
    never touches a working tree.  One fetch + rev-parse per repository
    root per probe instance; a probe instance lives for exactly one groom
    pass, so that observation is shared by every idea in the repository.
    """

    def __init__(self, *, runner=None, registry=None,
                 log_scan_limit: int = LOG_SCAN_LIMIT):
        # A root missing on this host (an idea recorded on another machine)
        # is read through the registered checkout of its owner/name slug,
        # whatever runner is injected.
        self._runner = runner if runner is not None else subprocess.run
        self._registry = registry
        self._log_scan_limit = int(log_scan_limit)
        self._authorities: dict[str, str] = {}
        self._checkouts: dict[str, str | ProbeUnavailable] = {}

    def _run_git(self, checkout: str, *args: str):
        try:
            return self._runner(
                ["git", "-C", str(checkout), *args],
                capture_output=True, text=True, timeout=60)
        except Exception as exc:
            raise ProbeUnavailable(f"git invocation failed: {exc}") from exc

    def _git(self, root: str, *args: str):
        return self._run_git(self._checkout(root), *args)

    def _checkout(self, root: str) -> str:
        """The directory git reads for root, resolved once per pass."""
        key = str(root)
        if key not in self._checkouts:
            try:
                self._checkouts[key] = (
                    key if os.path.isdir(key)
                    else self._registered_checkout(key))
            except ProbeUnavailable as exc:
                self._checkouts[key] = exc
        resolved = self._checkouts[key]
        if isinstance(resolved, ProbeUnavailable):
            raise resolved
        return resolved

    def _registered_checkout(self, root: str) -> str:
        """Map a missing root to the registered checkout of its slug."""
        from .repo_identity import github_slug
        path = PurePath(root)
        parts = path.parts[1:] if path.anchor else path.parts
        slug = github_slug("https://github.com/" + "/".join(parts[-2:])
                           ) if len(parts) >= 2 else None
        if slug is None:
            raise ProbeUnavailable(
                f"repository root {root} is missing and names no slug")
        checkout = self._slug_checkout(root, slug)
        origin = self._run_git(checkout, "config", "--get", "remote.origin.url")
        observed = github_slug((origin.stdout or "").strip()) if (
            origin.returncode == 0) else None
        if observed != slug:
            raise ProbeUnavailable(
                f"registered checkout {checkout} for {slug} has origin "
                f"{observed or 'unreadable'}")
        return checkout

    def _slug_checkout(self, root: str, slug: str) -> str:
        rows = [row for row in self._registry_rows()
                if str(row.get("slug") or "").lower() == slug
                and os.path.isdir(str(row.get("root") or ""))]
        if not rows:
            raise ProbeUnavailable(
                f"repository root {root} is missing and no registered "
                f"checkout exists for {slug}")
        rows.sort(key=lambda row: (row.get("source"), row.get("status"))
                  != ("github", "linked"))  # stable: linked rows first
        return str(rows[0]["root"])

    def _registry_rows(self) -> list:
        if self._registry is None:
            from . import paths
            from .repositories import RepositoryRegistry
            self._registry = RepositoryRegistry(paths.state_root())
        try:
            return self._registry.list()
        except Exception as exc:
            raise ProbeUnavailable(
                f"repository registry unreadable: {exc}") from exc

    def authority(self, root: str) -> str:
        """Resolve origin/main once per root; raise ProbeUnavailable on any gap."""
        key = str(root)
        if key in self._authorities:
            return self._authorities[key]
        fetch = self._git(key, "fetch", "origin", "--quiet")
        if fetch.returncode != 0:
            raise ProbeUnavailable("git fetch origin failed")
        resolved = self._git(
            key, "rev-parse", "--verify", "origin/main^{commit}")
        sha = (resolved.stdout or "").strip()
        if resolved.returncode != 0 or _SHA_RE.fullmatch(sha) is None:
            raise ProbeUnavailable("origin/main could not be resolved")
        self._authorities[key] = sha
        return sha

    def path_exists(self, root: str, authority: str, path: str) -> bool:
        """Existence of path at the observed authority commit.

        ls-tree separates the cases cat-file cannot (a missing path and a
        broken repository both exit 128 there): exit 0 with output is
        presence, exit 0 with empty output is ordinary absence, and any
        nonzero exit is a repository or object-read failure that must
        defer the finding (fail-closed evidence), never read as absence.
        """
        probe = self._git(root, "ls-tree", authority, "--", path)
        if probe.returncode != 0:
            raise ProbeUnavailable(
                f"git ls-tree failed (exit {probe.returncode})")
        return bool((probe.stdout or "").strip())

    def symbol_present(self, root: str, authority: str, symbol: str) -> bool:
        """Fixed-string presence of symbol in *.py at the authority commit."""
        found = self._git(
            root, "grep", "-l", "-F", "-e", symbol, authority, "--", "*.py")
        if found.returncode not in (0, 1):
            raise ProbeUnavailable("git grep failed")
        return bool((found.stdout or "").strip())

    def path_delivered(
        self, root: str, authority: str, path: str, queued_at: str,
    ) -> bool:
        """Delivery evidence for a path the idea text names.

        Existence alone proves nothing: an idea describing a gap names
        files that already exist.  The path must exist at the authority
        commit AND have been touched by a commit recorded after the idea
        was queued.
        """
        if not self.path_exists(root, authority, path):
            return False
        return self._changed_since(root, authority, queued_at, "--", path)

    def symbol_delivered(
        self, root: str, authority: str, symbol: str, queued_at: str,
    ) -> bool:
        """Delivery evidence for a symbol the idea text names.

        Present at the authority commit AND its occurrence count changed
        in some commit after the idea was queued (git pickaxe).
        """
        if not self.symbol_present(root, authority, symbol):
            return False
        return self._changed_since(
            root, authority, queued_at, f"-S{symbol}", "--", "*.py")

    def _changed_since(
        self, root: str, authority: str, queued_at: object, *selector: str,
    ) -> bool:
        stamp = _QUEUE_TIME_RE.match(str(queued_at or ""))
        if stamp is None:
            raise ProbeUnavailable(
                f"idea queue time unreadable: {queued_at!r}")
        log = self._git(
            root, "log", "-n1", "--format=%H",
            f"--since={stamp.group(0)}Z", authority, *selector)
        if log.returncode != 0:
            raise ProbeUnavailable(
                f"git log --since failed (exit {log.returncode})")
        return bool((log.stdout or "").strip())

    def merged_pr_commit(
        self, root: str, authority: str, pr_number: int, idea_id: str,
    ) -> str | None:
        """A bounded-history commit on origin/main binding the PR to the idea."""
        # Digit-bounded: "#42" must never match "#420" or "#142".
        needle_pr = re.compile(rf"(?<![\d#])#{int(pr_number)}(?!\d)")
        return self._idea_bound_commit(root, authority, idea_id, needle_pr)

    def idea_commit(
        self, root: str, authority: str, idea_id: str,
    ) -> str | None:
        """First bounded-history commit naming the idea; git failures raise."""
        return self._idea_bound_commit(root, authority, idea_id)

    def _idea_bound_commit(
        self, root: str, authority: str, idea_id: str, needle_pr=None,
    ) -> str | None:
        log = self._git(
            root, "log", "--format=%H%x00%B%x1e",
            f"-n{self._log_scan_limit}", authority)
        if log.returncode != 0:
            raise ProbeUnavailable("git log failed")
        for record in (log.stdout or "").split("\x1e"):
            if "\x00" not in record:
                continue
            sha, body = record.split("\x00", 1)
            sha = sha.strip()
            if (_SHA_RE.fullmatch(sha) is not None
                    and idea_id in body
                    and (needle_pr is None or needle_pr.search(body))):
                return sha
        return None


def is_gate_repair_idea(payload: dict) -> bool:
    """Recognize Brain gate-repair ideas by tag or the exact text shape."""
    tags = payload.get("tags")
    if isinstance(tags, list) and BRAIN_GATE_REPAIR_TAG in tags:
        return True
    text = payload.get("text")
    return isinstance(text, str) and bool(
        GATE_REPAIR_TITLE_RE.match(text.strip()))


def gate_repair_target(payload: dict) -> str | None:
    """The candidate SHA a recognized gate-repair idea is bound to."""
    if not is_gate_repair_idea(payload):
        return None
    text = payload.get("text")
    match = (GATE_REPAIR_TITLE_RE.match(text.strip())
             if isinstance(text, str) else None)
    return match.group(1) if match else None


#: Repo-wide process registries nearly every mission touches and idea
#: boilerplate routinely names ("append the module to the gate manifest
#: registry", ratchet-toll instructions).  Post-queue activity on them is
#: guaranteed, so alone they can never be delivery evidence: one sweep on
#: 2026-08-27 raised six spurious retirement prompts, each citing only
#: tests/gate_manifest.json after an unrelated merge appended a lane entry.
PROCESS_ARTIFACT_PATHS = frozenset({
    "tests/gate_manifest.json",
    "tools/slopcheck_baselines.json",
})
PROCESS_ARTIFACT_SYMBOLS = frozenset({
    "verification_preflight.hazardous_test_modules",
})


def extract_delivery_artifacts(text: str) -> dict:
    """Conservatively extract explicit PR numbers and file/symbol artifacts.

    Only explicit mentions are extracted — no fuzzy inference.  Extracted
    artifacts are suggestion-grade only: they must still be proven against
    origin/main before they ever reach the owner.
    """
    prs: set[int] = set()
    paths: set[str] = set()
    symbols: set[str] = set()
    for match in _PR_REFERENCE_RE.finditer(text):
        prs.add(int(match.group(1)))
    for match in _FILE_TOKEN_RE.finditer(text):
        paths.add(match.group(0))
    for match in _TEST_MODULE_RE.finditer(text):
        paths.add(match.group(0).replace(".", "/") + ".py")
    for match in _MODULE_SYMBOL_RE.finditer(text):
        token = match.group(0)
        if token.startswith("tests.test_"):
            continue  # already extracted as a test-module path
        if token.rsplit(".", 1)[1] in _FILE_SUFFIXES:
            continue  # the tail of an extracted file path, not a symbol
        symbols.add(token)
    for match in _TOP_FILE_RE.finditer(text):
        paths.add(match.group(1))
    for match in _BACKTICK_SNAKE_RE.finditer(text):
        symbols.add(match.group(1))
    for match in _STANDALONE_CLASS_RE.finditer(text):
        symbols.add(match.group(1))
    for match in _STANDALONE_PRIVATE_RE.finditer(text):
        symbols.add(match.group(0))
    for match in _CLASS_SYMBOL_RE.finditer(text):
        token = match.group(0)
        if token.rsplit(".", 1)[1] in _FILE_SUFFIXES:
            continue
        symbols.add(token)
    return {
        "prs": sorted(prs),
        "paths": sorted(paths - PROCESS_ARTIFACT_PATHS),
        "symbols": sorted(symbols - PROCESS_ARTIFACT_SYMBOLS),
    }


def suggestion_key(idea_id: str, evidence: list) -> str:
    """Deterministic dedupe key for one idea's observed evidence set.

    Deliberately EXCLUDES the authority commit: unchanged evidence must
    never re-prompt just because origin/main advanced — a keep answer (or
    a still-open Decision) suppresses the same evidence set permanently.
    The authority observed at suggestion time is recorded on the Decision
    payload instead.
    """
    blob = json.dumps(
        {"idea_id": idea_id, "evidence": evidence},
        sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def retirement_batch_key(repository_key: str, candidates: list[dict]) -> str:
    """Deterministic identity for one repository-scoped candidate cohort."""
    fingerprints = sorted(
        str(item["outcome_fingerprint"]) for item in candidates)
    blob = json.dumps(
        {"repository_key": repository_key,
         "outcome_fingerprints": fingerprints},
        sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def deploy_evidence_from_attestation(
    attestation: dict | None,
    canonical_repository_identity: Callable[[str], str],
) -> dict | None:
    """Project a continuous-deploy attestation into groom pass evidence.

    Returns None when the attestation is missing or unreadable — the caller
    defers every gate-repair idea rather than guessing.  The parked red tip
    is the attestation's ``failed_candidate.commit``; a successful deploy
    clears it.
    """
    if not isinstance(attestation, dict):
        return None
    checkout = attestation.get("checkout")
    if not (isinstance(checkout, str) and checkout.strip()):
        return None
    repository_key = _repository_key(
        {_RAW_REPOSITORY_ROOT_KEY: checkout}, canonical_repository_identity)
    failed = attestation.get("failed_candidate")
    # A failed_candidate that is PRESENT but not the expected dict shape,
    # or a dict whose commit is missing or not a full SHA, is unverifiable
    # evidence: treating it as either a parked red or a cleared one could
    # retire an idea on garbage. Defer the whole pass input instead —
    # ABSENCE stays legitimate (a successful deploy clears the red).
    if failed is not None and not isinstance(failed, dict):
        return None
    failed_sha = failed.get("commit") if isinstance(failed, dict) else None
    if isinstance(failed, dict) and (
            not isinstance(failed_sha, str)
            or _SHA_RE.fullmatch(failed_sha) is None):
        return None
    deployed = attestation.get("deployed_commit")
    if deployed is not None and (
            not isinstance(deployed, str)
            or _SHA_RE.fullmatch(deployed) is None):
        return None
    return {
        "repository_key": repository_key,
        "failed_candidate": failed_sha,
        "deployed_commit": deployed,
    }


def load_idea_pass(
    conn: sqlite3.Connection,
    *,
    canonical_repository_identity: Callable[[str], str],
) -> dict:
    """Load the read-only graph inputs one groom pass needs."""
    conn.row_factory = sqlite3.Row
    nodes = {}
    for row in conn.execute(
            "SELECT id,type,payload,created_at FROM nodes "
            "WHERE type IN ('Idea','Conversation','Decision')").fetchall():
        nodes[str(row["id"])] = {
            "type": str(row["type"]),
            "payload": json.loads(row["payload"]),
            "created_at": str(row["created_at"]),
        }
    edges = [
        (str(row["src"]), str(row["dst"]), str(row["type"]))
        for row in conn.execute(
            "SELECT src,dst,type FROM edges WHERE kind='asserted' "
            "AND type IN ('supersedes','derived_from') ORDER BY id"
        ).fetchall()
    ]
    return idea_pass_from_records(nodes, edges, canonical_repository_identity=canonical_repository_identity)


def idea_pass_from_records(nodes, edges, *, canonical_repository_identity):
    idea_ids = {node_id for node_id, node in nodes.items()
                if node["type"] == "Idea"}
    repository_key_for = {
        node_id: _repository_key(
            nodes[node_id]["payload"], canonical_repository_identity)
        for node_id in idea_ids
    }
    revisions = [(src, dst) for src, dst, kind in edges
                 if kind == "supersedes" and src in idea_ids
                 and dst in idea_ids
                 and repository_key_for[src] == repository_key_for[dst]
                 and _key_resolved(repository_key_for[src])]
    incoming = {dst for _, dst in revisions}
    planned = {dst for src, dst, kind in edges
               if kind == "derived_from" and dst in idea_ids
               and nodes.get(src, {}).get("type") == "Conversation"}
    from .idea_requirements import remaining
    actionable = sorted(
        node_id for node_id in idea_ids
        if nodes[node_id]["payload"].get("status") == "queued"
        and node_id not in incoming and node_id not in planned
        and not remaining(nodes[node_id]["payload"]))
    suggestion_keys = {
        str(node["payload"]["suggestion_key"])
        for node in nodes.values()
        if node["type"] == "Decision"
        and node["payload"].get("kind") == RETIREMENT_SUGGESTION_KIND
        and node["payload"].get("suggestion_key")
    }
    return {
        "nodes": nodes,
        "repository_key_for": repository_key_for,
        "actionable": actionable,
        "component": _components(idea_ids, revisions),
        "suggestion_keys": suggestion_keys,
    }


def obsolete_gate_repair_findings(
    pass_data: dict,
    deploy_evidence: dict | None,
) -> dict:
    """Gate-repair ideas whose named SHA is no longer the parked red tip.

    Returns {"retire": [...], "kept": [...], "defer": [...]}.  Retirement
    requires affirmative attestation evidence; any gap defers.
    """
    nodes = pass_data["nodes"]
    repository_key_for = pass_data["repository_key_for"]
    retire: list[dict] = []
    kept: list[dict] = []
    defer: list[dict] = []
    for idea_id in pass_data["actionable"]:
        payload = nodes[idea_id]["payload"]
        if not is_gate_repair_idea(payload):
            continue
        sha = gate_repair_target(payload)
        if sha is None:
            defer.append({
                "idea_id": idea_id,
                "reason": "gate-repair idea carries no extractable "
                          "candidate SHA",
            })
            continue
        if not isinstance(deploy_evidence, dict):
            defer.append({
                "idea_id": idea_id, "gate_sha": sha,
                "reason": "deploy attestation evidence unavailable",
            })
            continue
        if (deploy_evidence["repository_key"] != repository_key_for[idea_id]
                or not _key_resolved(deploy_evidence["repository_key"])
                or not _key_resolved(repository_key_for[idea_id])):
            defer.append({
                "idea_id": idea_id, "gate_sha": sha,
                "reason": (
                    "deploy attestation covers a different repository"
                    if deploy_evidence["repository_key"]
                    != repository_key_for[idea_id]
                    else "repository identity unresolved; manual only"),
            })
            continue
        parked = deploy_evidence["failed_candidate"]
        deployed = deploy_evidence["deployed_commit"]
        if parked == sha:
            kept.append({
                "idea_id": idea_id, "gate_sha": sha,
                "reason": f"{sha} is still the parked red tip",
            })
        elif parked is None and deployed is None:
            defer.append({
                "idea_id": idea_id, "gate_sha": sha,
                "reason": "attestation carries neither a deployed commit "
                          "nor a parked red tip",
            })
        else:
            retire.append({
                "idea_id": idea_id, "gate_sha": sha,
                "evidence": {
                    "kind": "deploy_attestation",
                    "parked_red_tip": parked,
                    "deployed_commit": deployed,
                },
            })
    return {"retire": retire, "kept": kept, "defer": defer}


def _first_line_key(text: object) -> str:
    """Normalized first line for forked-head duplicate detection."""
    if not isinstance(text, str) or not text.strip():
        return ""
    return " ".join(text.splitlines()[0].split()).casefold()


def forked_head_findings(pass_data: dict) -> dict:
    """Older queued heads a newer same-first-line head supersedes.

    Returns {"retire": [...], "defer": [...]}.  Scoped to one
    repository-scoped, supersedes-linked ancestry component; independent
    lifecycles and repositories are never collapsed.
    """
    nodes = pass_data["nodes"]
    actionable = set(pass_data["actionable"])
    repository_key_for = pass_data["repository_key_for"]
    findings: list[dict] = []
    defer: list[dict] = []
    seen_components: set[str] = set()
    for idea_id in pass_data["actionable"]:
        # Fail closed: collapsing forked heads is an automatic mutation, so
        # every head in play needs an actually resolved repository identity;
        # unresolved keys (rootless, or resolution failed) defer to manual
        # WITH a recorded reason so the pass Receipt reports the gap.
        if not _key_resolved(repository_key_for[idea_id]):
            defer.append({
                "idea_id": idea_id,
                "reason": "repository identity unresolved",
            })
            continue
        component = pass_data["component"][idea_id]
        component_key = min(component)
        if component_key in seen_components:
            continue
        seen_components.add(component_key)
        heads = [node_id for node_id in sorted(component)
                 if node_id in actionable]
        if len(heads) < 2:
            continue
        by_line: dict[str, list[str]] = {}
        for head in heads:
            by_line.setdefault(
                _first_line_key(nodes[head]["payload"].get("text")),
                []).append(head)
        for line, group in sorted(by_line.items()):
            if not line or len(group) < 2:
                continue
            newest = max(
                group, key=lambda node_id: (
                    nodes[node_id]["created_at"], node_id))
            for older in sorted(group):
                if older == newest:
                    continue
                findings.append({
                    "idea_id": older,
                    "kept_idea_id": newest,
                    "first_line": line,
                })
    return {"retire": findings, "defer": defer}


def delivery_suggestion_findings(
    pass_data: dict,
    *,
    probe,
    max_probes: int = MAX_PROBES_PER_PASS,
) -> dict:
    """Owner-confirmation suggestions from bounded origin/main evidence.

    Returns {"suggest": [...], "defer": [...]}.  Probes run read-only
    against the observed origin/main commit, one authority observation per
    canonical repository, and stop at the deterministic per-pass bound;
    unavailable observations defer unless idea-bound evidence already
    qualifies the suggestion.

    Only a commit naming both a referenced PR and the idea id, or an
    origin/main commit naming the idea id, qualifies a suggestion.  That
    idea-bound evidence comes first; path and symbol artifacts touched
    after queue time are supporting context only.  Artifacts alone defer
    for manual review, regardless of their count or deliverable wording.
    """
    nodes = pass_data["nodes"]
    repository_key_for = pass_data["repository_key_for"]
    remaining = {"count": max(0, int(max_probes))}
    suggest: list[dict] = []
    defer: list[dict] = []

    def budgeted(call: Callable[[], object]):
        if remaining["count"] <= 0:
            raise _ProbeBudgetExhausted
        remaining["count"] -= 1
        return call()

    by_repository: dict[str, list[tuple[str, str, dict]]] = {}
    for idea_id in pass_data["actionable"]:
        payload = nodes[idea_id]["payload"]
        if is_gate_repair_idea(payload):
            continue
        text = payload.get("text")
        artifacts = extract_delivery_artifacts(
            text if isinstance(text, str) else "")
        root = payload.get(_RAW_REPOSITORY_ROOT_KEY)
        if not (isinstance(root, str) and root.strip()):
            defer.append({
                "idea_id": idea_id,
                "reason": "no repository root recorded for artifact probes",
            })
            continue
        if not _key_resolved(repository_key_for[idea_id]):
            defer.append({
                "idea_id": idea_id,
                "reason": "repository identity unresolved; manual only",
            })
            continue
        by_repository.setdefault(
            repository_key_for[idea_id], []).append((idea_id, root, artifacts))

    for repository_key in sorted(by_repository):
        entries = sorted(by_repository[repository_key])
        root = entries[0][1]  # one origin/main observation per identity
        try:
            authority = budgeted(lambda: probe.authority(root))
        except _ProbeBudgetExhausted:
            for idea_id, _, _ in entries:
                defer.append({"idea_id": idea_id,
                              "reason": "probe budget exhausted"})
            continue
        except ProbeUnavailable as exc:
            for idea_id, _, _ in entries:
                defer.append({"idea_id": idea_id,
                              "reason": "origin/main observation "
                                        f"unavailable: {exc}"})
            continue
        for idea_id, _, artifacts in entries:
            queued_at = nodes[idea_id]["created_at"]
            text = nodes[idea_id]["payload"].get("text", "")
            evidence: list[dict] = []
            unavailable: str | None = None
            exhausted = False
            probes = (
                [("pr", value) for value in artifacts["prs"]]
                + [("commit", idea_id)]
                + [("path", value) for value in artifacts["paths"]]
                + [("symbol", value) for value in artifacts["symbols"]]
            )
            for kind, value in probes:
                try:
                    if kind == "pr":
                        sha = budgeted(lambda value=value: (
                            probe.merged_pr_commit(
                                root, authority, value, idea_id)))
                        if sha:
                            evidence.append({
                                "kind": "pull_request", "pr": value,
                                "merge_commit": sha,
                            })
                    elif kind == "commit":
                        sha = budgeted(lambda: probe.idea_commit(
                            root, authority, idea_id))
                        if sha:
                            evidence.append({"kind": "commit", "sha": sha})
                    elif kind == "path":
                        if budgeted(lambda value=value: probe.path_delivered(
                                root, authority, value, queued_at)):
                            evidence.append({"kind": "path", "path": value})
                    else:
                        if budgeted(
                                lambda value=value: probe.symbol_delivered(
                                    root, authority, value, queued_at)):
                            evidence.append(
                                {"kind": "symbol", "symbol": value})
                except _ProbeBudgetExhausted:
                    exhausted = True
                    break
                except ProbeUnavailable as exc:
                    unavailable = str(exc)
                    break
            lineage = [item for item in evidence
                       if item["kind"] in ("pull_request", "commit")]
            missing_binding = "; missing idea-bound evidence" if evidence else ""
            if exhausted and not lineage:
                defer.append({"idea_id": idea_id,
                              "reason": "probe budget exhausted" + missing_binding,
                              "evidence": evidence})
            elif unavailable is not None and not lineage:
                defer.append({
                    "idea_id": idea_id,
                    "reason": f"artifact evidence unavailable: {unavailable}"
                              + missing_binding,
                    "evidence": evidence,
                })
            else:
                if not lineage:
                    defer.append({
                        "idea_id": idea_id,
                        "reason": "missing idea-bound evidence: no commit "
                                  "names the idea id or binds its PR; "
                                  "manual only",
                        "evidence": evidence,
                    })
                    continue
                key = suggestion_key(idea_id, evidence)
                if key in pass_data["suggestion_keys"]:
                    continue  # already suggested; never re-prompt
                suggest.append({
                    "idea_id": idea_id,
                    "authority_sha": authority,
                    "evidence": evidence,
                    "suggestion_key": key,
                    "outcome_fingerprint": key,
                    "repository_key": repository_key,
                    "repository_root": root,
                    "title": str(text).splitlines()[0][:120] or idea_id,
                    # The immutable queued timestamp is the stable age datum;
                    # clients can render it relative to their own clock.
                    "age": queued_at,
                    "match_type": "delivery",
                    "proposed_retirement": "retire",
                })
    return {"suggest": suggest, "defer": defer}
