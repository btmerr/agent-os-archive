"""Evidence-based Idea retirement.

The deterministic groomers retire a queued Idea only when a completed
mission's title matches it or when two queued heads are forks. An Idea whose
outcome landed by hand, or under another title, survived until a person read
it (six of seventeen August Ideas on 2026-09-15). This pass asks a read-only
Oracle turn whether current main already delivers the Idea's stated outcome,
verifies every citation mechanically, and retires only on verified evidence.
An unverified or negative verdict leaves a dated stamp so the Idea is not
re-asked for a week and the report shows it was checked.
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from .oracle.transport import strict_response_schema

KIND = "groom_evidence"
ASSESSMENTS_PER_SWEEP = 2
MIN_IDEA_AGE_SECONDS = 24 * 3600
REASSESS_AFTER_SECONDS = 7 * 24 * 3600
TURN_TIMEOUT_SECONDS = 300.0
IDEA_TEXT_CHARS = 6000
PREFERRED_ENGINES = ("codex", "kimi", "claude")

SCHEMA = strict_response_schema("groom.evidence", {
    "type": "object",
    "additionalProperties": False,
    "required": ["delivered", "reason", "citations"],
    "properties": {
        "delivered": {"type": "boolean"},
        "reason": {"type": "string"},
        "citations": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["kind", "value"],
                "properties": {
                    "kind": {"type": "string", "enum": ["pull_request", "path"]},
                    "value": {"type": "string"},
                },
            },
        },
    },
})

PROMPT = """You are auditing one queued backlog Idea against the repository checked out in the current directory (its current main branch).

Decide whether the repository ALREADY delivers the outcome the Idea asks for. Be conservative: answer delivered=true only when you can cite concrete evidence that covers the whole stated outcome, not a partial or related change.

Citations must be one of:
- {{"kind": "pull_request", "value": "<number>"}} for a pull request already merged into main (find it with `git log --grep`).
- {{"kind": "path", "value": "<repo-relative path>::<function or class name>"}} for code that implements the outcome.

Do not modify anything. Reply with JSON only, matching the supplied schema. Keep the reason under 400 characters.

IDEA (created {created_at}):
{text}
"""

_lock = threading.Lock()
_inflight: set[str] = set()


def _text(idea) -> str:
    return str(idea.payload.get("text") or "")[:IDEA_TEXT_CHARS]


def _stamps(graph, idea_id: str) -> list:
    return [node for _, node in graph.neighbors(idea_id, edge_type="derived_from", direction="in")
            if node.type == "Evidence" and node.payload.get("kind") == KIND]


def latest_stamp(graph, idea_id: str):
    stamps = _stamps(graph, idea_id)
    return max(stamps, key=lambda node: float(node.payload.get("assessed_at") or 0)) if stamps else None


def candidates(graph, heads, *, now: float | None = None, budget: int = ASSESSMENTS_PER_SWEEP) -> list:
    """Oldest queued heads first, at least a day old, not stamped this week."""
    clock = time.time() if now is None else float(now)
    chosen = []
    for idea in sorted(heads, key=lambda node: node.created_at):
        if idea.payload.get("status") != "queued":
            continue
        if clock - _created_epoch(idea) < MIN_IDEA_AGE_SECONDS:
            continue
        stamp = latest_stamp(graph, idea.id)
        if stamp is not None and not _retry_soon(stamp) \
                and clock - float(stamp.payload.get("assessed_at") or 0) < REASSESS_AFTER_SECONDS:
            continue
        chosen.append(idea)
        if len(chosen) >= budget:
            break
    return chosen


def _retry_soon(stamp) -> bool:
    """A delivered verdict that did not retire (citation unverified, or the
    retirement seam refused) is retried on the next sweep, not next week."""
    return bool(stamp.payload.get("delivered")) and not bool(stamp.payload.get("retired"))


def _created_epoch(idea) -> float:
    try:
        import datetime as _dt
        return _dt.datetime.fromisoformat(str(idea.created_at).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def assess(transport, repo_root: Path, idea, *, model: str | None = None) -> dict:
    """One schema-forced, read-only Oracle turn; a malformed reply is a negative verdict."""
    turn = transport.run_turn(
        prompt=PROMPT.format(created_at=str(idea.created_at)[:10], text=_text(idea)),
        workdir=Path(repo_root), schema=SCHEMA, model=model,
        timeout_seconds=TURN_TIMEOUT_SECONDS, reasoning_effort="low")
    try:
        parsed = json.loads(turn.message)
    except (TypeError, ValueError):
        parsed = None
    if not isinstance(parsed, Mapping) or not isinstance(parsed.get("citations"), list):
        return {"delivered": False, "reason": "reply did not match the schema",
                "citations": [], "engine": getattr(transport, "engine_id", None)}
    citations = [
        {"kind": str(item.get("kind")), "value": str(item.get("value"))[:300]}
        for item in parsed["citations"] if isinstance(item, Mapping)
        and item.get("kind") in {"pull_request", "path"} and str(item.get("value") or "").strip()]
    return {"delivered": bool(parsed.get("delivered")), "reason": str(parsed.get("reason") or "")[:400],
            "citations": citations, "engine": getattr(transport, "engine_id", None)}


def verify_citations(repo_root: Path, citations: list, *, run: Callable = subprocess.run) -> list:
    """Keep only citations the checkout itself confirms."""
    root = Path(repo_root)
    verified = []
    for item in citations:
        kind, value = item.get("kind"), str(item.get("value") or "").strip()
        if kind == "pull_request":
            number = re.sub(r"\D", "", value)
            if not number:
                continue
            # Merge commits say "Merge pull request #N from ..."; squash
            # merges end the subject with "(#N)".
            proc = run(["git", "-C", root.as_posix(), "log", "--format=%s", "--fixed-strings",
                        "--grep", f"#{number}", "--max-count=20", "HEAD"],
                       capture_output=True, text=True, timeout=30)
            merged = re.compile(rf"(?:Merge pull request #{number}\b|\(#{number}\)\s*$)")
            if proc.returncode == 0 and any(merged.search(line) for line in proc.stdout.splitlines()):
                verified.append({"kind": kind, "value": number})
        elif kind == "path":
            path, _, symbol = value.partition("::")
            target = (root / path).resolve()
            if not path or ".." in Path(path).parts or root.resolve() not in target.parents or not target.is_file():
                continue
            if symbol:
                try:
                    if not re.search(r"\b" + re.escape(symbol) + r"\b", target.read_text(errors="replace")):
                        continue
                except OSError:
                    continue
            verified.append({"kind": kind, "value": value})
    return verified


def record(graph, idea, verdict: dict, verified: list, *, retired: bool, head: str | None, now: float | None = None):
    node = graph.put_node("Evidence", {
        "kind": KIND, "idea_id": idea.id, "assessed_at": time.time() if now is None else float(now),
        "delivered": bool(verdict.get("delivered")), "reason": verdict.get("reason"),
        "citations": list(verdict.get("citations") or []), "verified_citations": list(verified),
        "retired": bool(retired), "engine": verdict.get("engine"), "repository_head": head,
    }, {"creator": "agentos"})
    graph.put_edge(node.id, idea.id, "derived_from")
    return node


def retirement_reason(verified: list) -> str:
    cited = ", ".join(
        f"PR #{item['value']}" if item["kind"] == "pull_request" else item["value"] for item in verified)
    return f"Evidence-based grooming: current main already delivers this outcome ({cited})."


def run_assessments(graph, ideas, *, transport, repo_root_for: Callable, retire: Callable,
                    verify: Callable = verify_citations, head_for: Callable | None = None,
                    now: float | None = None) -> list:
    """Assess each Idea once; retire only on verified evidence. Never raises past one Idea."""
    outcomes = []
    for idea in ideas:
        outcome = {"idea_id": idea.id, "retired": False, "delivered": False, "verified": 0}
        try:
            root = repo_root_for(idea)
            if root is None:
                outcome["skipped"] = "repository_root_unavailable"
                outcomes.append(outcome)
                continue
            verdict = assess(transport, Path(root), idea)
            verified = verify(Path(root), verdict["citations"]) if verdict["delivered"] else []
            retired = bool(verdict["delivered"] and verified) and bool(
                retire(idea.id, retirement_reason(verified), verified))
            record(graph, idea, verdict, verified, retired=retired,
                   head=head_for(Path(root)) if head_for else None, now=now)
            outcome.update(retired=retired, delivered=verdict["delivered"], verified=len(verified))
        except Exception as exc:  # one failed Idea must not stop the pass
            outcome["error"] = f"{type(exc).__name__}: {exc}"[:300]
        outcomes.append(outcome)
    return outcomes


def schedule(graph, ideas, *, key: str, worker: Callable[[], object]) -> bool:
    """Run one background pass per graph key; return whether one was started."""
    if not ideas:
        return False
    with _lock:
        if key in _inflight:
            return False
        _inflight.add(key)

    def run() -> None:
        try:
            worker()
        finally:
            with _lock:
                _inflight.discard(key)

    threading.Thread(target=run, name="agentos-groom-evidence", daemon=True).start()
    return True


HEADS_LIMIT = 500


def queued_heads(graph) -> list:
    """Queued Idea heads (no successor revision), oldest first, bounded."""
    from .storage.graph import NODE_COLUMNS, _node
    with graph.database.transaction(graph.scope) as conn:
        rows = conn.execute(
            f"SELECT {NODE_COLUMNS} FROM graph_nodes n WHERE n.workspace_id=%s AND n.project_id=%s "
            "AND n.type='Idea' AND n.query_payload->>'status'='queued' "
            "AND NOT EXISTS (SELECT 1 FROM graph_edges e WHERE e.workspace_id=n.workspace_id "
            "AND e.project_id=n.project_id AND e.dst=n.id AND e.type='supersedes') "
            "ORDER BY n.created_at ASC, n.id ASC LIMIT %s",
            (graph.scope.workspace, graph.project, HEADS_LIMIT)).fetchall()
    return [_node(row) for row in rows]


def git_head(root: Path) -> str | None:
    proc = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                          capture_output=True, text=True, timeout=30)
    return proc.stdout.strip() or None


def retire_by_evidence(service, idea_id: str, reason: str, verified: list) -> bool:
    """Retire a queued head on verified evidence.

    Unlike the deterministic groomers this does not refuse an Idea that was
    ever planned: ``planning_conversation`` matches any past planning turn,
    which kept every once-planned Idea alive forever. An active planning job
    still blocks, and the head must still be the queued revision assessed.
    """
    graph = service.graph
    evidence = [f"{item['kind']}:{item['value']}" for item in verified]
    from agentos.errors import ServiceError
    from .storage.ideas import retire_current
    try:
        with graph.transaction() as tx:
            retire_current(tx, idea_id, reason, actor="agentos", evidence=evidence,
                           expected_head=idea_id, reject_conversation=False)
        return True
    except ServiceError:
        return False


def sweep(service) -> dict:
    """Schedule one bounded background pass for the service; never raises."""
    try:
        from .storage.ideas import repository_root
        transports = getattr(service, "transports", None) or {}
        transport = next((transports[name] for name in PREFERRED_ENGINES if name in transports), None)
        if transport is None:
            return {"scheduled": 0, "reason": "no_transport"}
        graph = service.graph
        ideas = candidates(graph, queued_heads(graph))
        key = f"{graph.scope.workspace}:{graph.project}"

        def root_for(idea):
            root = repository_root(idea)
            return root if root and Path(root).is_dir() else None

        started = schedule(graph, ideas, key=key, worker=lambda: run_assessments(
            graph, ideas, transport=transport, repo_root_for=root_for,
            retire=lambda idea_id, reason, verified: retire_by_evidence(
                service, idea_id, reason, verified), head_for=git_head))
        return {"scheduled": len(ideas) if started else 0,
                "ideas": [idea.id for idea in ideas] if started else []}
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"[:300]
        try:
            service.graph.put_node("Event", {"kind": "groom_evidence.degraded", "at": time.time(),
                                             "error": detail}, {"creator": "agentos"})
        except Exception:
            pass
        return {"scheduled": 0, "degraded": detail}

