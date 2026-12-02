"""Read-only senses the Operator Brain may call inside one turn.

The Brain's dumbness was never a model problem: it could act but not look.
Every fact it had arrived in a pre-built projection, so anything the
projection omitted was invisible and it could only report absence.

These senses close that gap on the safe side of the line. A sense NEVER
changes state, never reaches the network, never reads a credential, and
never grants authority. Effects keep their existing typed vocabulary and
their authority-envelope checks; a sense result is untrusted observed
data, and callers must not let it widen what the Brain is allowed to do.

Guarantees each sense upholds:

- argv execution only (no shell), fixed executables, scrubbed environment;
- every model-supplied path resolved and required to stay inside the
  repository root, symlinks included;
- bounded reads: a sense never loads more than it will return, so a huge
  file costs its ceiling rather than its size;
- bounded output (truncation is recorded, never silently dropped);
- bounded wall time per call;
- a stable, recordable description of what was observed.

`run_evidence` reads outside the repository root,
because a run directory lives under the state root by construction. It is
still not a free path read: the directory comes from the Run node the graph
already recorded, never from the model, and only three fixed evidence
filenames are read from it. The model supplies a run id and nothing else.
`gate_diagnostics` reads only fixed deploy artifacts under the service state
root, bound to the requested candidate SHA and this repository's identity.
"""

from __future__ import annotations

import os
import json
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .mission_contract import mission_contract

#: One sense call's output ceiling. Truncation is reported in the result.
MAX_OUTPUT_CHARS = 20_000
#: Wall-clock ceiling for one sense call.
SENSE_TIMEOUT_SECONDS = 20.0
#: Rows any graph sense may return.
MAX_ROWS = 50
#: Bytes of run evidence read per file. Run logs are unbounded by nature, so
#: the tail is seeked to, never loaded whole.
RUN_EVIDENCE_TAIL_BYTES = 4_000
#: Evidence files `run_evidence` may read from a recorded run directory.
RUN_EVIDENCE_FILES = ("outcome", "exit", "stderr")
MISSION_DETAIL_SCHEMA = "agentos.brain.mission-detail.v2"

SENSE_NAMES = (
    "read_file", "list_dir", "grep", "git_log", "git_show",
    "queued_ideas", "mission_detail", "run_evidence", "planning_job", "node_detail", "oracle_gap", "gate_diagnostics",
)


class SenseError(RuntimeError):
    """A sense was refused: bad argument, escape attempt, or missing tool."""

    def __init__(self, code: str, detail: object = None) -> None:
        super().__init__(f"{code}: {detail}" if detail is not None else code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class SenseResult:
    """One observation: what was asked, what came back, what was cut."""

    sense: str
    request: Mapping[str, object]
    output: str
    truncated: bool
    exit_code: int | None = None

    def as_record(self) -> dict[str, object]:
        """Graph-recordable shape; the output itself stays bounded."""
        return {
            "sense": self.sense,
            "request": dict(self.request),
            "output": self.output,
            "truncated": self.truncated,
            "exit_code": self.exit_code,
            "trust": "untrusted_observation",
        }


def _bounded(text: str) -> tuple[str, bool]:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text, False
    return text[:MAX_OUTPUT_CHARS] + "\n[... truncated ...]", True


def _bounded_tail(path: Path, limit: int) -> str:
    """The last `limit` bytes of a file, without reading the rest of it."""
    try:
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - limit))
            return stream.read(limit).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _resolved_within(root: Path, candidate: str) -> Path:
    """Resolve `candidate` under `root`, refusing every escape."""
    if not isinstance(candidate, str) or not candidate.strip():
        raise SenseError("sense.path_required")
    if "\x00" in candidate:
        raise SenseError("sense.path_invalid", candidate[:80])
    target = (root / candidate).resolve()
    root_resolved = root.resolve()
    if target != root_resolved and root_resolved not in target.parents:
        raise SenseError("sense.path_outside_repository", candidate[:120])
    return target


def _scrubbed_env() -> dict[str, str]:
    """A minimal environment: no credentials, no ambient Agent OS state."""
    return {
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "HOME": "/nonexistent",
        "LC_ALL": "C",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
    }


def _run(argv: Sequence[str], *, cwd: Path,
         run=subprocess.run) -> tuple[str, int]:
    executable = shutil.which(argv[0], path=_scrubbed_env()["PATH"])
    if executable is None:
        raise SenseError("sense.executable_missing", argv[0])
    try:
        completed = run(
            [executable, *argv[1:]], cwd=str(cwd), env=_scrubbed_env(),
            capture_output=True, text=True, timeout=SENSE_TIMEOUT_SECONDS,
            check=False)
    except subprocess.TimeoutExpired:
        raise SenseError("sense.timeout", argv[0]) from None
    except (OSError, ValueError) as exc:
        raise SenseError("sense.execution_failed", str(exc)[:200]) from None
    text = (completed.stdout or "") + (completed.stderr or "")
    return text, int(completed.returncode)


def _require_str(args: Mapping[str, object], key: str, *,
                 limit: int = 500) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise SenseError("sense.argument_required", key)
    if len(value) > limit:
        raise SenseError("sense.argument_too_long", key)
    return value.strip()


def _int_arg(args: Mapping[str, object], key: str, *,
             default: int, maximum: int) -> int:
    value = args.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return max(1, min(int(value), maximum))


def _offset(args):
    value = args.get('offset', 0)
    return min(value, 16_000_000) if type(value) is int and value >= 0 else 0


class BrainSenses:
    """Read-only sensing bound to one repository root and one graph."""

    def __init__(self, *, repo_root: str | Path, graph, jobs=None, history_reader=None,
                 run=subprocess.run, state_root=None, mission_reader=None, repository_matches=None) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.graph = graph
        self.jobs = jobs
        self.history_reader = history_reader
        self.state_root = state_root
        self.mission_reader = mission_reader
        self.repository_matches = repository_matches
        self._mission_observation = None
        self._run = run

    def describe(self) -> list[dict[str, str]]:
        """The vocabulary offered to the model, with argument shapes."""
        entries = [
            {"sense": "read_file",
             "args": "path (repo-relative), max_lines (optional), offset (optional byte offset)",
             "returns": "file contents, bounded"},
            {"sense": "list_dir",
             "args": "path (repo-relative)",
             "returns": "directory entries"},
            {"sense": "grep",
             "args": "pattern, path (optional, repo-relative)",
             "returns": "matching lines with file:line"},
            {"sense": "git_log",
             "args": "path (optional), limit (optional)",
             "returns": "recent commits touching the path"},
            {"sense": "git_show",
             "args": "commit (sha or ref), path (optional)",
             "returns": "commit message and diff, bounded"},
            {"sense": "queued_ideas",
             "args": "limit (optional)",
             "returns": (
                 "queued Ideas in this repository, owner or machine, with "
                 "fresh mechanical deps_unmet and rejection streak. "
                 "Re-check queued_ideas each turn before deciding dependencies. "
                 "Dependencies count as met exactly when deps_unmet=[]. "
                 "Thread memory about dependencies is never authoritative.")},
            {"sense": "mission_detail",
             "args": ("mission_id, offset (optional character offset), expected_digest (required after first page)"
                      if self.mission_reader is not None else "mission_id"),
             "returns": ("current status, recovery/readiness and all linked artifact references first, then full canonical detail including the complete Mission contract; paged. Raw artifact bodies are not duplicated here: each returned node_detail request retrieves the full record, including planning history and exact command output. Stale pages require restarting at offset 0."
                         if self.mission_reader is not None else "goal, recent events and linked Decision synopsis; full operational detail unavailable in this context")},
            {"sense": "run_evidence",
             "args": "run_id",
             "returns": "outcome, exit code, and stderr tail of one run"},
            {"sense": "planning_job", "args": "job_id, offset (optional character offset)",
             "returns": "native planning status, version, request, result, attempt errors and transcript summary; paged"},
            {"sense": "node_detail", "args": "node_id, mission_id (required for Run/Receipt), offset (optional character offset)",
             "returns": "complete recorded spec, conversation, decision or evidence; paged, untrusted"},
            {"sense": "oracle_gap", "args": "offset (optional character offset)",
             "returns": "repository-wide historical planning and review performance; potentially expensive, request only when needed"},
            {"sense": "gate_diagnostics", "args": "commit (exact 40-character SHA), offset (optional character offset)",
             "returns": "candidate-bound release gate failures and retained child evidence; paged, with explicit missing-evidence status"},
        ]
        unavailable = {'planning_job': self.jobs is None, 'oracle_gap': self.history_reader is None,
                       'gate_diagnostics': self.state_root is None}
        return [entry for entry in entries if not unavailable.get(entry['sense'], False)]

    def observe(self, sense: str, args: Mapping[str, object] | None = None
                ) -> SenseResult:
        """Execute one named sense; raises SenseError on refusal."""
        if sense not in SENSE_NAMES:
            raise SenseError("sense.unknown", sense)
        arguments = dict(args or {})
        handler = getattr(self, f"_sense_{sense}")
        output, exit_code = handler(arguments)
        bounded, truncated = _bounded(output)
        return SenseResult(sense=sense, request=arguments, output=bounded,
                           truncated=truncated, exit_code=exit_code)

    # -- filesystem senses -------------------------------------------------

    def _sense_read_file(self, args: Mapping[str, object]):
        target = _resolved_within(self.repo_root, _require_str(args, "path"))
        if not target.is_file():
            raise SenseError("sense.not_a_file", str(args.get("path"))[:120])
        max_lines = _int_arg(args, "max_lines", default=400, maximum=2000)
        offset = _offset(args)
        try:
            with target.open("r", encoding="utf-8", errors="replace") as handle:
                handle.seek(offset)
                # Bounded by characters before lines: a file with no newline
                # must cost one output ceiling, not its whole size.
                chunk = handle.read(MAX_OUTPUT_CHARS + 1)
        except OSError as exc:
            raise SenseError("sense.unreadable", str(exc)[:200]) from None
        return "".join(chunk.splitlines(keepends=True)[:max_lines]), 0

    def _page(self, value, args):
        from .brain_gate import redact_diagnostics
        normalized = json.loads(json.dumps(value, default=lambda item: dict(item)
            if isinstance(item, Mapping) else str(item), ensure_ascii=False))
        body = json.dumps(redact_diagnostics(normalized), ensure_ascii=False)
        offset = _offset(args)
        end = min(len(body), offset + MAX_OUTPUT_CHARS - 150)
        return (f'offset={offset}; next_offset={end if end < len(body) else None}; '
                f'total_chars={len(body)}\n' + body[offset:end]), 0

    def _sense_planning_job(self, args):
        identity = _require_str(args, 'job_id', limit=128)
        job = self.jobs.get(identity) if self.jobs is not None else None
        if job is None:
            raise SenseError('sense.planning_job_unknown', identity)
        return self._page(job, args)

    def _sense_gate_diagnostics(self, args):
        from .brain_gate import candidate_diagnostics
        from .repo_identity import resolve_repository_identity
        if self.state_root is None:
            raise SenseError("sense.gate_diagnostics_unavailable")
        if args.get("path"):
            raise SenseError("sense.gate_diagnostics_has_no_path_argument")
        try:
            value = candidate_diagnostics(self.state_root, _require_str(args, "commit", limit=40),
                repository_identity=resolve_repository_identity(self.repo_root))
        except ValueError:
            raise SenseError("sense.candidate_sha_required") from None
        return self._page(value, args)

    def _sense_oracle_gap(self, args):
        if self.history_reader is None:
            raise SenseError('sense.history_unavailable')
        return self._page(self.history_reader(), args)

    def _sense_node_detail(self, args):
        from .mission_queries import raw_node
        identity = _require_str(args, 'node_id', limit=64)
        node = self.graph.get(identity)
        if node is None or node.type not in {'Idea', 'Conversation', 'Mission', 'Decision', 'Answer', 'Evidence', 'Review', 'Event', 'Run', 'Receipt', 'PullRequest'}:
            raise SenseError('sense.node_unknown', identity)
        if args.get('mission_id') or node.type in {'Run', 'Receipt', 'PullRequest'}:
            mission = self._scoped_mission(args)
            from .bundles import collect_mission_bundle
            if node.id not in {item.id for item in self._bundle_nodes(collect_mission_bundle(self.graph, mission.id))}:
                raise SenseError('sense.artifact_outside_mission', identity)
        # Keep the original payload prefix stable for in-flight character pages.
        return self._page({'id': node.id, 'type': node.type, 'payload': node.payload,
                           **raw_node(node)}, args)

    def _sense_list_dir(self, args: Mapping[str, object]):
        target = _resolved_within(self.repo_root, args.get("path") or ".")
        if not target.is_dir():
            raise SenseError("sense.not_a_directory",
                             str(args.get("path"))[:120])
        entries = sorted(
            (entry.name + ("/" if entry.is_dir() else ""))
            for entry in os.scandir(target))
        return "\n".join(entries[:500]), 0

    def _sense_grep(self, args: Mapping[str, object]):
        pattern = _require_str(args, "pattern", limit=200)
        where = args.get("path") or "."
        target = _resolved_within(self.repo_root, where)
        relative = target.relative_to(self.repo_root).as_posix() or "."
        if shutil.which("rg", path=_scrubbed_env()["PATH"]) is not None:
            return _run(
                ["rg", "--line-number", "--no-heading", "--max-count", "40",
                 "--max-columns", "300", "--", pattern, relative],
                cwd=self.repo_root, run=self._run)
        # The hosted core image has no ripgrep, so every grep failed there and
        # a planning job gave up (2026-11-08, job 2d7f612b). git grep works in
        # a snapshot with or without .git and also skips ignored files.
        output, code = _run(
            ["git", "grep", "--no-index", "--line-number", "-I", "--max-count", "40",
             "-E", "-e", pattern, "--", relative],
            cwd=self.repo_root, run=self._run)
        return "\n".join(line[:300] for line in output.splitlines()), code

    # -- git senses --------------------------------------------------------

    def _sense_git_log(self, args: Mapping[str, object]):
        limit = _int_arg(args, "limit", default=15, maximum=100)
        argv = ["git", "log", f"-{limit}", "--format=%h %ad %s",
                "--date=short"]
        if args.get("path"):
            target = _resolved_within(self.repo_root, args["path"])
            argv += ["--", target.relative_to(self.repo_root).as_posix()]
        return _run(argv, cwd=self.repo_root, run=self._run)

    def _sense_git_show(self, args: Mapping[str, object]):
        commit = _require_str(args, "commit", limit=200)
        if commit.startswith('-') or any(char in commit for char in " \t\n;|&$`"):
            raise SenseError("sense.commit_invalid", commit[:80])
        argv = ["git", "show", "--no-ext-diff", "--no-textconv", "--stat", "--patch", commit]
        if args.get("path"):
            target = _resolved_within(self.repo_root, args["path"])
            argv += ["--", target.relative_to(self.repo_root).as_posix()]
        return _run(argv, cwd=self.repo_root, run=self._run)

    # -- graph senses ------------------------------------------------------

    def _sense_queued_ideas(self, args: Mapping[str, object]):
        """Queued Idea heads in THIS repository, marked owner or machine."""
        from .brain_delegation import (
            dependency_unmet_streak, owner_queued, unmet_dependencies,
        )
        from .brain_trust import OPERATOR_ACTOR
        limit = _int_arg(args, "limit", default=20, maximum=MAX_ROWS)
        rows = []
        for node in self.graph.nodes_of_type("Idea", limit=1000):
            payload = node.payload
            # Ideas keep the checkout path recorded where they were written;
            # another host's clone of the same repository still owns them.
            root = str(payload.get("repository_root") or "")
            matches = (self.repository_matches(root) if self.repository_matches is not None
                       else root == str(self.repo_root))
            if payload.get("status") != "queued" or not matches:
                continue
            owner = owner_queued(self.graph, node, actor=OPERATOR_ACTOR,
                                 repo_root=str(self.repo_root))
            unmet = [finding.get("entry", finding.get("type"))
                     for finding in unmet_dependencies(self.graph, node)]
            streak = dependency_unmet_streak(self.graph, node.id)
            rows.append(
                f"{node.id}  {'owner' if owner else 'machine'}  "
                f"{str(payload.get('text') or '')[:160]!r} "
                f"deps_unmet={unmet!r} streak={streak}")
            if len(rows) >= limit:
                break
        return ("\n".join(rows) if rows else "no queued ideas"), 0

    def _sense_mission_detail(self, args: Mapping[str, object]):
        mission_id = _require_str(args, "mission_id", limit=64)
        node = self.graph.get(mission_id)
        if node is None or node.type != "Mission":
            raise SenseError("sense.mission_unknown", mission_id)
        if self.mission_reader is not None:
            return self._full_mission_detail(args)
        payload = node.payload
        mission = mission_contract(dict(payload))
        lines = [
            f"mission {node.id}",
            f"goal: {mission.goal[:400]}",
            f"outcome: {mission.outcome[:400]}",
            f"engine: {mission.engine}",
        ]
        # neighbors() has no defined order, so sort before taking the last
        # ten: node ids are ULIDs, which sort by creation time.
        events = sorted(
            (event for _, event in self.graph.neighbors(
                node.id, edge_type="produced", direction="out")
             if event.type == "Event"),
            key=lambda event: event.id)[-10:]
        for event in events:
            lines.append(
                f"  event {event.payload.get('kind')} "
                f"{str(event.payload.get('blocked_reason') or '')[:200]}")
        from .brain_gate import redact_diagnostics
        decisions = sorted((card for _, card in self.graph.neighbors(
            node.id, edge_type="decides", direction="in") if card.type == "Decision"),
            key=lambda card: card.id, reverse=True)[:5]
        for card in decisions:
            summary = str(card.payload.get("diagnostic") or card.payload.get("why_now")
                          or card.payload.get("question") or card.payload.get("title") or "")
            lines.append("  recorded_decision " + json.dumps(redact_diagnostics({
                "id": card.id, "kind": card.payload.get("kind"), "summary": summary[:1200],
                "summary_truncated": len(summary) > 1200,
                "full_evidence": {"sense": "node_detail", "node_id": card.id}})))
        return "\n".join(lines), 0

    def _scoped_mission(self, args):
        identity = _require_str(args, 'mission_id', limit=64)
        node = self.graph.get(identity)
        if node is None or node.type != 'Mission':
            raise SenseError('sense.mission_unknown', identity)
        root = (node.payload.get('repository') or {}).get('root')
        if not root:
            raise SenseError('sense.mission_repository_unknown', identity)
        matches = (self.repository_matches(root) if self.repository_matches is not None
                   else str(root) == str(self.repo_root))
        if not matches:
            raise SenseError('sense.mission_outside_repository', identity)
        return node

    def _bundle_nodes(self, bundle):
        nodes = [bundle.mission, bundle.idea, bundle.conversation, *bundle.events, *bundle.receipts]
        nodes.extend(node for _, node in self.graph.neighbors(
            bundle.mission.id, edge_type='produced', direction='out') if node.type == 'Evidence')
        for decision, answers in bundle.decisions:
            nodes.extend((decision, *answers))
        for run in bundle.runs:
            nodes.extend((run.run, *run.events, *run.evidence, *run.reviews, *run.pull_requests))
        return [node for node in nodes if node is not None]

    def _full_mission_detail(self, args):
        from .brain_gate import redact_diagnostics
        from .bundles import collect_mission_bundle
        from .ids import content_digest
        from .storage.query_documents import read_scope
        with read_scope(self.graph):
            mission = self._scoped_mission(args)
            detail = self.mission_reader(mission.id)
            if detail.get('mission_id') != mission.id:
                raise SenseError('sense.mission_detail_mismatch')
            bundle = collect_mission_bundle(self.graph, mission.id)
            nodes = {node.id: node for node in self._bundle_nodes(bundle)}
            current = detail.get('run_id')
            active = next((item for item in bundle.runs if item.run.id == current), None)
            priority = {node.id for node in (*active.evidence, *active.reviews)} if active else set()
            priority.update((detail.get('decision_id'), detail.get('recovery_decision_id')))
            priority.update(node.id for node in nodes.values()
                if node.payload.get('kind') in ('run.incomplete', 'git.inspection_failed')
                or node.payload.get('effect') == 'workflow_effect_failure')
            ordered = sorted(nodes.values(), key=lambda node: (node.id != current, node.id not in priority, node.id))
            material = {key: detail.get(key) for key in (
                'mission_id', 'mission_digest', 'state', 'run_id', 'updated_at', 'blocked_reason', 'superseded_by')}
            digest = content_digest({'schema': MISSION_DETAIL_SCHEMA,
                'status': material, 'nodes': [(node.id, node.digest) for node in ordered]})
            value = {'schema': MISSION_DETAIL_SCHEMA, 'mission_id': mission.id, 'state': detail.get('state'),
                'blocked_reason': detail.get('blocked_reason'),
                'current_run': {'id': current, 'status': 'recorded' if active is not None else
                                'missing' if current else 'not_recorded'},
                'current_status': {key: detail.get(key) for key in (
                    'displayed_state', 'superseded_by', 'merged', 'updated_at', 'conversation_id',
                    'decision_id', 'recovery_decision_id', 'recovery_hint', 'spec_readiness')},
                'mission_contract_read': {'sense': 'node_detail', 'args': {'node_id': mission.id, 'mission_id': mission.id}},
                'artifact_body_access': 'Every artifact_refs read returns the complete raw node, with character paging. Linked bodies are not duplicated in this view.',
                'artifact_refs': [{'id': node.id, 'type': node.type, 'digest': node.digest,
                    'passed': node.payload.get('passed'),
                    'kind': node.payload.get('kind') or node.payload.get('effect'),
                    'read': {'sense': 'node_detail', 'args': {'node_id': node.id, 'mission_id': mission.id}}}
                    for node in ordered],
                'runs': [{'id': item.run.id, 'current': item.run.id == current,
                          'evidence_ids': [node.id for node in item.evidence],
                          'review_ids': [node.id for node in item.reviews],
                          'delivery_ids': [node.id for node in item.pull_requests]} for item in bundle.runs],
                'detail': detail}
        if _offset(args) and not args.get('expected_digest'):
            raise SenseError('sense.mission_observation_digest_required')
        if args.get('expected_digest') and args['expected_digest'] != digest:
            raise SenseError('sense.mission_observation_stale')
        if _offset(args):
            if self._mission_observation is None or self._mission_observation[0] != digest:
                raise SenseError('sense.mission_observation_unavailable')
        else:
            clean = json.loads(json.dumps(value, default=lambda item: dict(item)
                if isinstance(item, Mapping) else str(item)))
            self._mission_observation = digest, redact_diagnostics({'observation_digest': digest, **clean})
        return self._page(self._mission_observation[1], args)

    def _sense_run_evidence(self, args: Mapping[str, object]):
        run_id = _require_str(args, "run_id", limit=64)
        node = self.graph.get(run_id)
        if node is None or node.type != "Run":
            raise SenseError("sense.run_unknown", run_id)
        run_dir = node.payload.get("run_dir")
        if not isinstance(run_dir, str) or not run_dir:
            return "run has no recorded run_dir", 0
        directory = Path(run_dir)
        parts = [f"run {node.id}", f"run_dir: {run_dir}"]
        for name in RUN_EVIDENCE_FILES:
            candidate = directory / name
            if not candidate.is_file():
                continue
            text = _bounded_tail(candidate, RUN_EVIDENCE_TAIL_BYTES)
            parts.append(f"--- {name} ---\n{text}")
        return "\n".join(parts), 0
