"""Line-anchored review comments on the exact candidate diff (roadmap C06, first slice).

A reviewer comments on a file and line range of one candidate: the comment
binds the repository, base and head commits, the path, the range and the
SHA-256 of the exact lines it was written against. After the agent's next
candidate, each thread is re-read against the new head:

- ``open``: the anchored lines are unchanged at the same range;
- ``outdated``: those lines changed or moved; the comment is never attached
  to different lines, and the original anchor stays as written;
- ``addressed``: the agent reported it addressed (not acceptance), even
  where that revision changed the anchored lines;
- ``resolved``: the reviewer accepted it.

Each row also carries ``edit``, the bounded diff of the lines it was written
against since its candidate, and the check rows recorded for exactly the
checked head. Only the owner resolves or reopens; a mark is refused unless it
names exactly the current candidate head, and a mark naming a head older than
the thread's newest recorded head is refused too. A comment carries a request
id, and repeating that id returns the original thread without appending.

``feedback`` renders the open threads as bounded revision text for the
coding agent, and each (thread, head) pair is sent at most once.
``request_revision`` turns a send into one planning reply on the Build's
own planning conversation, asking for a revised spec from the reviewed
head; each Build and head earns at most one, and a missing or forked
planning conversation is refused as ``review.revision_unavailable``.
Threads are kept append-only in the state root, so history survives
refresh and moving between devices. Unsent reviewer drafts live beside them in their own state
file, one per repository, head, path, range and author; a draft never
appears in ``threads`` or ``feedback`` until ``submit_draft`` turns it into
a comment.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import subprocess
import time
import uuid
from urllib.parse import parse_qs, unquote

from . import gate_reissue, paths
from .build_product import BuildProduct, BuildProductError
from .ids import ulid, utc_now

STORE = "review-threads.jsonl"
DRAFTS = "review-drafts.json"
REVISION_REQUESTED = "review.revision_requested"
REVISION_METHOD = "review_revision"
FEEDBACK_LIMIT = 4000
MAX_THREADS = 20
_EDIT_LINES = 60
_DIFF_FILES = 80
_DIFF_LINES = 4000
_DIFF_BYTES = 1_000_000
_DIFF_TIMEOUT = 5


def _diff_output(process):
    """Read bounded chunks without waiting indefinitely for a newline or EOF."""
    deadline, size, pending = time.monotonic() + _DIFF_TIMEOUT, 0, b""
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise TimeoutError
            chunk = os.read(process.stdout.fileno(), 8192)
            if not chunk:
                if pending:
                    yield pending.decode("utf-8", "replace")
                return
            size += len(chunk)
            if size > _DIFF_BYTES:
                raise TimeoutError
            parts = (pending + chunk).split(b"\n")
            pending = parts.pop()
            for line in parts:
                yield line.decode("utf-8", "replace")


def _diff_file(header):
    # Git quotes paths containing tabs, newlines or quotes even with quotePath=false.
    path = header[len("diff --git "):]
    if path.startswith('"'):
        path, _ = json.JSONDecoder().raw_decode(path)
        path = path[2:]
    else:
        path = path[2:]
        path = path[:(len(path) - 3) // 2]  # --no-renames: both paths are identical.
    return {"path": path, "hunks": []}


def _parse_diff(lines):
    result = {"files": [], "truncated": False}
    file, hunk, head = None, None, 0
    for count, line in enumerate(lines, 1):
        if line.startswith("diff --git "):
            if len(result["files"]) == _DIFF_FILES:
                result["truncated"] = True
                break
            file, hunk = _diff_file(line), None
            result["files"].append(file)
        elif file is not None and line.startswith("@@ "):
            head = int(re.search(r"\+(\d+)", line)[1])
            hunk = {"header": line, "lines": []}
            file["hunks"].append(hunk)
        elif hunk is not None and line[:1] in (" ", "+", "-"):
            kind = {" ": "context", "+": "added", "-": "removed"}[line[0]]
            numbered = kind != "removed"
            hunk["lines"].append({"kind": kind, "text": line[1:], "head": head if numbered else None})
            head += int(numbered)
        if count >= _DIFF_LINES:
            result["truncated"] = True
            break
    return result


def candidate_diff(root, base, head):
    """The candidate patch, with bounded output, elapsed time and head line numbers."""
    if not base or not head:
        return {"files": [], "truncated": False, "error": "review.diff_unavailable"}
    process = subprocess.Popen(
        ["git", "-C", str(root), "-c", "core.quotePath=false", "diff", "--no-ext-diff",
         "--no-textconv", "--no-color", "--no-renames", "--src-prefix=a/", "--dst-prefix=b/",
         "-U3", base, head, "--"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    stopped = False
    try:
        result = _parse_diff(_diff_output(process))
        stopped = result["truncated"]
    except TimeoutError:
        result, stopped = {"files": [], "truncated": True}, True
    finally:
        if stopped:
            process.terminate()
        try:
            process.wait(timeout=_DIFF_TIMEOUT)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            stopped = True
        process.stdout.close()
    if process.returncode and not stopped:
        return {"files": [], "truncated": False, "error": "review.diff_unavailable"}
    return result


def _lines(root, head, path) -> list[str] | None:
    result = subprocess.run(["git", "-C", str(root), "show", f"{head}:{path}"],
                            capture_output=True, text=True, check=False, timeout=60)
    return result.stdout.splitlines() if result.returncode == 0 else None


def _anchor(lines, start, end) -> str:
    return hashlib.sha256("\n".join(lines[start - 1:end]).encode()).hexdigest()


def _events(state_dir) -> list[dict]:
    try:
        return [json.loads(line) for line in (Path(state_dir) / STORE).read_text().splitlines() if line]
    except OSError:
        return []


def _append(state_dir, row) -> dict:
    with open(Path(state_dir) / STORE, "a") as stream:
        stream.write(json.dumps(row, sort_keys=True) + "\n")
    return row


def comment(state_dir, *, root, repository, base, head, path, start, end, body, author, request_id,
            now=None) -> dict:
    """Record one comment; a repeated ``request_id`` returns the stored thread and appends nothing."""
    if not request_id:
        raise ValueError("review.request_id_required")
    for row in _events(state_dir):
        if row["event"] == "comment" and row.get("request_id") == request_id:
            return row
    lines = _lines(root, head, path)
    if lines is None or not 1 <= start <= end <= len(lines):
        raise ValueError("review.anchor_outside_file")
    if not body.strip():
        raise ValueError("review.body_required")
    return _append(state_dir, {"event": "comment", "thread": uuid.uuid4().hex[:16], "repository": repository,
                               "base": base, "head": head, "path": path, "start": start, "end": end,
                               "anchor": _anchor(lines, start, end), "excerpt": lines[start - 1][:120],
                               "body": body.strip()[:2000], "author": author, "request_id": request_id,
                               "at": time.time() if now is None else now})


def _thread_heads(state_dir, thread) -> list[str]:
    events = [row for row in _events(state_dir) if row["thread"] == thread]
    if not any(row["event"] == "comment" for row in events):
        raise ValueError("review.thread_unknown")
    return [row["head"] for row in events]


def mark(state_dir, thread, state, *, actor, head, current, owner=False, now=None) -> dict:
    """Record a mark; only the owner resolves or reopens, and only at the current candidate head.

    A head other than ``current``, or one older than the thread's newest
    recorded head, is refused before anything is written.
    """
    if state not in ("addressed", "resolved", "reopened"):
        raise ValueError("review.mark_invalid")
    if state != "addressed" and not owner:
        raise ValueError("review.mark_forbidden")
    heads = _thread_heads(state_dir, thread)
    if not current or head != current or (head in heads and heads[-1] != head):
        raise ValueError("review.mark_stale")
    return _append(state_dir, {"event": state, "thread": thread, "actor": actor, "head": head,
                               "at": time.time() if now is None else now})


def _edit(root, row, head) -> str | None:
    """Diff hunks from the commented head to ``head`` that overlap the original range."""
    result = subprocess.run(["git", "-C", str(root), "diff", "-U1", row["head"], head, "--", row["path"]],
                            capture_output=True, text=True, check=False, timeout=60)
    kept, keep = [], False
    for line in result.stdout.splitlines():
        if line.startswith("@@"):
            first, _, count = line.split()[1][1:].partition(",")
            keep = int(first) <= row["end"] and row["start"] < int(first) + max(int(count or 1), 1)
        if keep:
            kept.append(line)
    return "\n".join(kept[:_EDIT_LINES]) or None


def _checks(checks, head) -> dict:
    ran = [check for check in (checks or {}).get(head) or [] if check.get("head", head) == head]
    return {"checks": ran, "checks_status": "fresh" if ran else "missing"}


def _row(row, *, root, head, last) -> dict:
    lines = _lines(root, head, row["path"])
    same = (lines is not None and row["end"] <= len(lines)
            and _anchor(lines, row["start"], row["end"]) == row["anchor"])
    # Addressing a thread usually rewrites its lines, so the agent's mark outranks the drift.
    state = ("resolved" if last == "resolved" else "addressed" if last == "addressed"
             else "outdated" if not same else "open")
    return {**{key: row[key] for key in ("thread", "path", "start", "end", "body", "author",
                                         "head", "anchor", "excerpt")},
            "state": state, "commented_on": row["head"], "checked_at_head": head,
            "edit": None if state == "open" else _edit(root, row, head)}


def threads(state_dir, *, root, head, repository=None, checks=None) -> list[dict]:
    """Every thread's state against ``head``, with its original anchor intact.

    ``checks`` maps a head to its check rows; only rows for exactly ``head`` attach.
    """
    events = _events(state_dir)
    last = {row["thread"]: row["event"] for row in events if row["event"] != "comment"}
    return [{**_row(row, root=root, head=head, last=last.get(row["thread"])), **_checks(checks, head)}
            for row in events
            if row["event"] == "comment" and (not repository or row["repository"] == repository)]


def feedback(state_dir, *, root, head, repository=None, now=None) -> dict:
    """Bounded revision text for the open threads; each thread is sent once per head."""
    open_rows = [row for row in threads(state_dir, root=root, head=head, repository=repository)
                 if row["state"] == "open"]
    sent = {(row["thread"], row["head"]) for row in _events(state_dir) if row["event"] == "sent"}
    fresh = [row for row in open_rows if (row["thread"], head) not in sent][:MAX_THREADS]
    text = "\n".join(f"{row['path']}:{row['start']}-{row['end']}: {row['body']}" for row in fresh)[:FEEDBACK_LIMIT]
    for row in fresh:
        _append(state_dir, {"event": "sent", "thread": row["thread"], "head": head,
                            "at": time.time() if now is None else now})
    return {"head": head, "threads": [row["thread"] for row in fresh], "text": text,
            "already_sent": len(open_rows) - len(fresh)}


def _revision_source(graph, build_id):
    """The Build's one planning conversation, its Runs and its current Run.

    A missing or forked planning conversation, or a Build without a Run, is
    ``review.revision_unavailable``.
    """
    conversation, lineage, _markers = gate_reissue.planning_lineage(graph, build_id)
    runs = [node for _, node in graph.neighbors(build_id, edge_type="executed_as", direction="out")
            if node.type == "Run"]
    if conversation is None or lineage.get("unobservable") or not runs:
        raise ValueError("review.revision_unavailable")
    return conversation, runs, max(runs, key=lambda run: (run.created_at, run.id))


def revision_message(build_id, head, text) -> str:
    """Ask for a revised spec from the reviewed head, ending with the feedback text."""
    return (f"Revise the spec for Build {build_id} to address review feedback on its reviewed head commit "
            f"{head}. Start from that retained candidate and change its code only where the review threads "
            "below require it. Keep every other success criterion, included scope, writable path, exclusion "
            "and limit unchanged, including all verification and authority bounds. "
            "Produce a new spec for ordinary approval.\n\nReview feedback:\n" + text)


def request_revision(service, build_id, head, sent) -> str | None:
    """Queue one planning reply for the threads ``feedback`` sent; returns its Job id.

    Nothing sent, or a ``review.revision_requested`` Event already recorded
    for this Build and head, queues nothing and returns None.
    """
    if not sent.get("threads"):
        return None
    graph = service.graph
    with graph.transaction() as tx:
        conversation, runs, run = _revision_source(graph, build_id)
        if any(event.payload.get("mission_id") == build_id and event.payload.get("head") == head
               for node in runs for event in tx.produced_events(node.id, kind=REVISION_REQUESTED)):
            return None
        job_id = ulid()
        request = {"conversation_id": conversation.id, "actor": gate_reissue.ACTOR,
                   "message": revision_message(build_id, head, sent["text"])}
        marker = tx.put_node("Event", {"kind": REVISION_REQUESTED, "at": utc_now(), "mission_id": build_id,
                                       "run_id": run.id, "head": head, "threads": list(sent["threads"]),
                                       "job_id": job_id, "conversation_id": conversation.id},
                             {"creator": gate_reissue.ACTOR})
        tx.put_edge(run.id, marker.id, "produced")
    gate_reissue._accept_reply(service, job_id, request, {
        "source_kind": REVISION_METHOD, "actor": gate_reissue.ACTOR, "conversation_id": conversation.id,
        "submitted_text": request["message"], "engine": str(conversation.payload.get("engine") or "codex"),
        f"{REVISION_METHOD}_event": marker.id})
    return job_id


def _drafts(state_dir) -> dict:
    try:
        return json.loads((Path(state_dir) / DRAFTS).read_text())
    except FileNotFoundError:
        return {}


def _write_drafts(state_dir, saved) -> None:
    path = Path(state_dir) / DRAFTS
    temporary = path.with_name(f".{DRAFTS}.{uuid.uuid4().hex}")
    temporary.write_text(json.dumps(saved, indent=1, sort_keys=True) + "\n")
    os.replace(temporary, path)


def save_draft(state_dir, *, repository, base, head, path, start, end, body, author, now=None) -> dict:
    """Keep one unsent draft per repository, head, path, range and author; a later save replaces it."""
    if not 1 <= start <= end:
        raise ValueError("review.anchor_outside_file")
    if not body.strip():
        raise ValueError("review.body_required")
    key = json.dumps([repository, head, path, start, end, author])
    draft = hashlib.sha256(key.encode()).hexdigest()[:16]
    row = {"draft": draft, "repository": repository, "base": base, "head": head, "path": path,
           "start": start, "end": end, "body": body.strip()[:2000], "author": author,
           "request_id": uuid.uuid4().hex, "at": time.time() if now is None else now}
    saved = _drafts(state_dir)
    saved[draft] = row
    _write_drafts(state_dir, saved)
    return row


def drafts(state_dir, *, repository=None, head=None, author=None) -> list[dict]:
    """The saved drafts, oldest save first, optionally narrowed to a repository, head or author."""
    wanted = {"repository": repository, "head": head, "author": author}
    return sorted((row for row in _drafts(state_dir).values()
                   if all(value is None or row[key] == value for key, value in wanted.items())),
                  key=lambda row: (row["at"], row["draft"]))


def discard_draft(state_dir, draft) -> dict:
    """Remove a draft without creating a thread."""
    saved = _drafts(state_dir)
    if draft not in saved:
        raise ValueError("review.draft_unknown")
    row = saved.pop(draft)
    _write_drafts(state_dir, saved)
    return row


def submit_draft(state_dir, draft, *, root, now=None) -> dict:
    """Turn a draft into one comment, then remove it; a retried submit reuses the draft's request id."""
    row = _drafts(state_dir).get(draft)
    if row is None:
        raise ValueError("review.draft_unknown")
    made = comment(state_dir, root=root, request_id=row["request_id"], now=now,
                   **{key: row[key] for key in ("repository", "base", "head", "path", "start", "end",
                                                "body", "author")})
    saved = _drafts(state_dir)
    if saved.get(draft, {}).get("request_id") == row["request_id"]:
        del saved[draft]
        _write_drafts(state_dir, saved)
    return made


def _http_error(exc) -> tuple[dict, int]:
    if isinstance(exc, BuildProductError):
        return {"error": exc.code, "detail": exc.detail}, 404
    code = str(exc)
    if not code.startswith("review."):
        raise exc
    code = "review.owner_required" if code == "review.mark_forbidden" else code
    status = {"review.owner_required": 403, "review.mark_stale": 409,
              "review.thread_unknown": 404, "review.draft_unknown": 404,
              "review.revision_unavailable": 409}.get(code, 400)
    return {"error": code, "detail": code}, status


def _authority(request, agent, posted) -> tuple[str | None, bool]:
    """The authenticated actor and owner flag; body fields grant nothing."""
    from .server import _owner_actor, _post_ctx, _route_deps

    if agent:
        principal = _post_ctx(request).principal if posted else getattr(request, "_agent_principal", None)
        actor = _post_ctx(request).actor if posted else getattr(principal, "principal_id", None)
        return actor, getattr(principal, "owner", False) is True
    actor = _owner_actor(request) if posted else (getattr(request, "_native_browser_actor", None)
                                                  or _route_deps(request).ts_identity or "brian")
    return actor, getattr(request, "_native_browser_owner", False) is True


def _serve(request, service, parsed, match, action) -> None:
    """Send ``action(view, actor, owner, body)`` for the Build in the path, or its named refusal."""
    from .server import _post_ctx

    agent, posted = parsed.path.startswith("/api/agent/"), request.command == "POST"
    actor, owner = _authority(request, agent, posted)
    try:
        view = BuildProduct(service).get(unquote(match.group(1)))
        result, status = action(view, actor, owner, _post_ctx(request).body if posted else {}), 200
    except (BuildProductError, ValueError) as exc:
        result, status = _http_error(exc)
    if agent and posted:
        _post_ctx(request).result, _post_ctx(request).result_status = result, status
    else:
        request._send_json(result, status=status)


def http_get(request, service, parsed, match) -> None:
    """List threads using the Build's repository and checks for exactly its candidate."""
    def listing(view, _actor, _owner, _body) -> dict:
        proof, repository = view["proof"], view["repository"]
        candidate = proof["candidate_revision"]
        head = parse_qs(parsed.query).get("head", [candidate])[0]
        verification = proof["verification"]
        checks = {head: [verification]} if candidate == head and verification else None
        return {"head": head, "threads": threads(paths.state_root(), root=repository["root"],
                                                 repository=repository["slug"], head=head, checks=checks),
                "diff": candidate_diff(repository["root"], proof["base_commit"], head)
                if head == candidate else None}
    _serve(request, service, parsed, match, listing)


def _http_fields(body) -> dict:
    if not isinstance(body.get("path"), str) or not body["path"]:
        raise ValueError("review.path_required")
    if any(type(body.get(key)) is not int for key in ("start", "end")):
        raise ValueError("review.anchor_outside_file")
    if not isinstance(body.get("body"), str):
        raise ValueError("review.body_required")
    return {key: body[key] for key in ("path", "start", "end", "body")}


def _http_comment(body, view, actor) -> dict:
    fields = _http_fields(body)
    if not isinstance(body.get("request_id"), str):
        raise ValueError("review.request_id_required")
    return comment(paths.ensure_state_root(), root=view["repository"]["root"],
                   repository=view["repository"]["slug"], base=view["proof"]["base_commit"],
                   head=view["proof"]["candidate_revision"], author=actor, request_id=body["request_id"],
                   **fields)


def http_post(request, service, parsed, match) -> None:
    """Comment or mark as the authenticated actor, with authority from the principal."""
    def commented_or_marked(view, actor, owner, body) -> dict:
        if match.lastindex == 1:
            if not owner:
                raise ValueError("review.owner_required")
            return _http_comment(body, view, actor)
        return mark(paths.state_root(), unquote(match.group(2)), body.get("state"), actor=actor, owner=owner,
                    head=body.get("head"), current=view["proof"]["candidate_revision"])
    _serve(request, service, parsed, match, commented_or_marked)


def _http_save_draft(body, view, actor) -> dict:
    fields = _http_fields(body)
    head = view["proof"]["candidate_revision"]
    lines = _lines(view["repository"]["root"], head, fields["path"])
    if lines is None or fields["end"] > len(lines):
        raise ValueError("review.anchor_outside_file")
    return save_draft(paths.ensure_state_root(), repository=view["repository"]["slug"],
                      base=view["proof"]["base_commit"], head=head, author=actor, **fields)


def http_drafts(request, service, parsed, match) -> None:
    """The owner's drafts and feedback at the Build's candidate: list, save, submit, discard or send.

    A draft is found only among the actor's own drafts for the Build's
    repository; any other draft is ``review.draft_unknown``.
    """
    def drafted(view, actor, owner, body) -> dict:
        if not owner:
            raise ValueError("review.owner_required")
        repository, head = view["repository"], view["proof"]["candidate_revision"]
        if parsed.path.endswith("/review-feedback"):
            build_id = unquote(match.group(1))
            _revision_source(service.graph, build_id)
            sent = feedback(paths.ensure_state_root(), root=repository["root"], head=head,
                            repository=repository["slug"])
            return {**sent, "revision": request_revision(service, build_id, head, sent)}
        if parsed.path.endswith("/review-drafts"):
            if request.command == "POST":
                return _http_save_draft(body, view, actor)
            return {"head": head, "drafts": drafts(paths.state_root(), repository=repository["slug"],
                                                   head=head, author=actor)}
        draft = unquote(match.group(2))
        if draft not in {row["draft"] for row in drafts(paths.state_root(), repository=repository["slug"],
                                                         author=actor)}:
            raise ValueError("review.draft_unknown")
        if parsed.path.endswith("/discard"):
            return discard_draft(paths.state_root(), draft)
        return submit_draft(paths.state_root(), draft, root=repository["root"])
    _serve(request, service, parsed, match, drafted)


def add_cli(sub):
    review = sub.add_parser("review-thread", help="line-anchored review comments on a candidate")
    actions = review.add_subparsers(dest="review_action", required=True)
    made = actions.add_parser("comment", help="comment on lines of one candidate")
    for name in ("--repo", "--repository", "--base", "--head", "--path", "--body"):
        made.add_argument(name, required=True)
    made.add_argument("--lines", required=True, help="START-END at the head")
    made.add_argument("--author", required=True, help="who wrote the comment")
    listed = actions.add_parser("list", help="every thread's state at a head")
    listed.add_argument("--repo", required=True)
    listed.add_argument("--head", required=True)
    marked = actions.add_parser("mark", help="addressed (agent); resolving or reopening needs the owner's routes")
    marked.add_argument("thread")
    marked.add_argument("state", choices=("addressed", "resolved", "reopened"))
    marked.add_argument("--head", required=True)
    marked.add_argument("--author", required=True, help="who records the mark")
    sent = actions.add_parser("feedback", help="bounded revision text for the open threads, once per head")
    sent.add_argument("--repo", required=True)
    sent.add_argument("--head", required=True)


def cli(args, out=None):
    """Run one review-thread action; the CLI names its author and never holds owner authority."""
    import sys
    out, state_dir = out or sys.stdout, paths.state_root()
    try:
        if args.review_action == "comment":
            start, _, end = args.lines.partition("-")
            result = comment(state_dir, root=args.repo, repository=args.repository, base=args.base,
                             head=args.head, path=args.path, start=int(start), end=int(end or start),
                             body=args.body, author=args.author, request_id=uuid.uuid4().hex)
        elif args.review_action == "list":
            result = threads(state_dir, root=args.repo, head=args.head)
        elif args.review_action == "mark":
            result = mark(state_dir, args.thread, args.state, actor=args.author, head=args.head,
                          current=args.head, owner=False)
        else:
            result = feedback(state_dir, root=args.repo, head=args.head)
    except ValueError as exc:
        print(json.dumps(_http_error(exc)[0], indent=2), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2), file=out)
    return 0
