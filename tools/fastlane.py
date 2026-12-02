#!/usr/bin/env python3
"""Deterministic fast-lane driver: one command per repeatable step.

The fast lane (owner decision 2026-07-30) removed mission-side ceremony,
which made the OPERATOR loop the remaining source of hand-error: fetch
the digest, copy the base commit, approve with both, kick the run, poll
for the merge, prove the deployed surface. Doing that by hand cost a
stale-sha approval round and several transcription mistakes.

Every subcommand is idempotent to re-run and exits non-zero on anything
that is not the expected state, so it can be chained in a shell.

    tools/fastlane.py ship spec.json        # submit_spec → approve → run
    tools/fastlane.py ship --allow-duplicate spec.json  # skip the active-duplicate refusal
    tools/fastlane.py state <mission_id>    # state + current run binding as JSON
    tools/fastlane.py lineage <mission_id>  # print state/trigger/actor history
    tools/fastlane.py watch <mission_id>    # transitions until terminal
    tools/fastlane.py deployed [<sha>]      # wait for live build == sha
    tools/fastlane.py gateblock             # last deploy-gate failure, if any
    tools/fastlane.py groom                 # read-only duplicate/completed Ideas
    tools/fastlane.py landpr <num>          # compose+push a clean PR; conflicts stop
    tools/fastlane.py landmain              # rebase and push once; deploy gates exact main
    tools/fastlane.py mergetrain <num> [<num> ...]  # compose several reviewed PRs in order, one gate, one push
    tools/fastlane.py landclean <sha> [...] # confirm, compose, gate impacted lanes, push
    tools/fastlane.py landclean --expect N  # confirm the number of commits to land
    tools/fastlane.py landclean ... --serial  # hold the landing lock for the whole cycle
    tools/fastlane.py landclean ... --override "<reason>"  # bypass the impacted-lane gate, durably recorded
    tools/fastlane.py refreshclis           # re-vendor engine CLI help, then landclean
    tools/fastlane.py parityproof           # run Seatbelt parity proof canonically

`ship` never invents repository facts: submit_spec re-observes the
repository server-side, and the approval quotes the digest and base the
server returned — never a value typed by the caller. Guard checks (test
lane registration, containment hazards) are likewise server truth: they
live in agentos/verification_preflight.py and run at approve for every
lane; ship surfaces the server's preflight findings instead of
recomputing any of them.
"""

from __future__ import annotations

# Run as a script, tools/ is sys.path[0] and tools/operator.py shadows the
# stdlib operator module (json → re → functools → collections imports it).
import os as _os
import sys as _sys
_TOOLS_DIR = _os.path.realpath(_os.path.dirname(_os.path.abspath(__file__)))
_sys.path[:] = [entry for entry in _sys.path
                if _os.path.realpath(entry or _os.curdir) != _TOOLS_DIR]

import json
import math
from contextvars import ContextVar
import os
import plistlib
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentos.queue_groom import groom_report as _groom_report
from agentos.git_inspection import (
    CanonicalCheckoutRefreshError, handoff_pushed_commit,
)
from agentos import landing as landing_mod
from agentos.repo_identity import ALIAS_MAP_FILENAME, resolve_repository_identity

HOST_TOOLCHAIN_ROOT = Path("~/.local/state/agent-os-v1").expanduser()
STATE = Path(os.environ.get("AGENTOS_STATE_ROOT") or str(HOST_TOOLCHAIN_ROOT)).expanduser()
#: The continuous-deploy LaunchAgent (tools/install-continuous-deploy.py).
#: Landing gates take its EnvironmentVariables so a landing cannot pass or
#: fail differently from a deploy because of the caller's shell. Test seam.
DEPLOY_JOB_PLIST = Path(
    "~/Library/LaunchAgents/com.brian.agentos.continuous-deploy.plist").expanduser()
#: The gate Python carries the PostgreSQL driver. With native storage
#: selected, the graph reads below (latest_state, watch) need it; under the
#: system Python they raised storage.native_runtime_unavailable after a
#: mission had already been submitted, approved and started (2026-09-14).
GATE_PYTHON = HOST_TOOLCHAIN_ROOT / "postgres-python" / "bin" / "python"


def ensure_native_driver(argv: list[str]) -> None:
    """Re-exec under the gate Python when native storage needs its driver."""
    from agentos.storage.runtime import selected_config
    if selected_config(STATE) is None:
        return
    try:
        import psycopg  # noqa: F401
        return
    except ImportError:
        pass
    # Identity by interpreter prefix, not by resolved executable: the gate
    # venv's python is a symlink chain onto the same Homebrew binary as the
    # system python, so resolve() cannot tell them apart.
    already_gate = (Path(sys.prefix).resolve() == GATE_PYTHON.parent.parent.resolve()
                    or os.environ.get("AGENTOS_FASTLANE_REEXEC") == "1")
    if already_gate:
        raise SystemExit(
            "native storage is selected but the gate Python at "
            f"{GATE_PYTHON} has no PostgreSQL driver")
    if not GATE_PYTHON.is_file():
        raise SystemExit(
            "native storage is selected but this Python has no PostgreSQL driver "
            f"and the gate Python is missing at {GATE_PYTHON}")
    os.execve(str(GATE_PYTHON), [str(GATE_PYTHON), *argv],
              {**os.environ, "AGENTOS_FASTLANE_REEXEC": "1"})
AGENT_API = "http://127.0.0.1:4747/api/agent/v1"
TERMINAL = {"CANCELLED", "FAILED", "RECOVERY_REQUIRED", "MERGED"}


def mcp(tool: str, args: dict | None = None) -> dict:
    """One MCP call; a client timeout is not a failure of the server."""
    argv = [sys.executable, "tools/mcpcall.py", tool]
    if args is not None:
        argv.append(json.dumps(args))
    done = subprocess.run(argv, cwd=ROOT, capture_output=True, text=True,
                          timeout=900)
    text = (done.stdout or "").strip()
    try:
        return json.loads(text)
    except ValueError:
        raise SystemExit(
            f"{tool}: unparseable result (client timeout is common; verify "
            f"state with `fastlane.py watch` before retrying)\n"
            f"{(done.stderr or text)[-400:]}")


def latest_state(mission_id: str) -> tuple[str | None, str, str]:
    """(state, trigger, blocked) from the graph, the canonical record."""
    from agentos.storage.runtime import open_graph, selected_config
    if selected_config(STATE) is not None:
        from agentos.storage.node_reads import select
        graph = open_graph(STATE)
        try:
            events = select(graph, 'Event', payload={'mission': mission_id},
                            limit=1, insertion_order=True)
            payload = events[0].payload if events else {}
            return (payload.get('state'), str(payload.get('trigger') or ''),
                    str(payload.get('blocked') or ''))
        finally:
            graph.close()
    import sqlite3
    uri = f"file:{STATE / 'graph.sqlite3'}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    try:
        row = conn.execute(
            "SELECT payload FROM nodes WHERE type='Event'"
            " AND json_extract(payload,'$.mission')=?"
            " ORDER BY rowid DESC LIMIT 1", (mission_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return None, "", ""
    payload = json.loads(row[0])
    return (payload.get("state"), str(payload.get("trigger") or ""),
            str(payload.get("blocked") or ""))


def _groom_repository_identity(repository_root: str) -> str:
    """The same canonical-identity resolver agentos/service.py injects."""
    return resolve_repository_identity(
        repository_root, alias_map_path=STATE / ALIAS_MAP_FILENAME)


def groom(graph_path: str | Path | None = None) -> int:
    """Print deterministic, read-only duplicate and completed-Idea evidence."""
    path = Path(graph_path) if graph_path is not None else STATE / "graph.sqlite3"
    from agentos.report_graph import ReportGraphError, open_report_connection
    try:
        with open_report_connection(path, explicit=graph_path is not None) as conn:
            report = _groom_report(
                conn, canonical_repository_identity=_groom_repository_identity)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError,
            ReportGraphError) as exc:
        print(f"groom: cannot read graph database {path}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True, separators=(",", ":")))
    return 0


def _agent_token() -> str:
    """The Agent API bearer token, resolved exactly like tools/mcpcall.py."""
    token = os.environ.get("AGENTOS_AGENT_TOKEN", "").strip()
    if token:
        return token
    try:
        return (STATE / "agent-token").read_text().strip()
    except OSError:
        return ""


def _server_repositories() -> list[dict] | None:
    """The server's repository registry, or None when it cannot be asked."""
    import urllib.request
    request = urllib.request.Request(
        f"{AGENT_API}/repos",
        headers={"Authorization": f"Bearer {_agent_token()}"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            body = json.loads(response.read())
    except (OSError, ValueError):
        return None
    return body if isinstance(body, list) else None


def _canonical_submission_root(repo_root: str) -> str:
    """Resolve the linked checkout submit_spec will observe, from the server.

    The server's repositories API is the one implementation of
    canonical-root resolution (agentos/repositories.py canonical_root,
    which submit_spec itself resolves through); the client only looks its
    own checkout up in the server's answer — a row whose canonical path or
    recorded aliases name this checkout yields that row's canonical path,
    and no matching row means the server would observe this checkout
    as-is. Only when the server cannot be asked at all does the caller's
    path substitute, and that is said loudly: silently syncing the wrong
    checkout is the divergence that produced stale-base missions.
    """
    fallback = str(repo_root)
    rows = _server_repositories()
    if rows is None:
        print(f"WARN canonical-root resolution: server unreachable at "
              f"{AGENT_API}; falling back to the caller's path {fallback} "
              "— verify it IS the checkout submit_spec will observe")
        return fallback
    selected = Path(fallback).expanduser().resolve()
    for row in rows:
        if not isinstance(row, dict):
            continue
        canonical = str(row.get("path") or row.get("root") or "")
        candidates = [canonical, *(str(a) for a in row.get("aliases") or [])]
        if any(candidate and
               Path(candidate).expanduser().resolve() == selected
               for candidate in candidates):
            return canonical or fallback
    return fallback


def _sync_repo(repo_root: str) -> None:
    """Fast-forward the submission checkout to origin/main before observing.

    submit_spec stamps the base from the checkout it observes; a checkout
    left behind after another merge produces a stale-base mission whose
    overlapping edits conflict at merge time (observed 2026-07-31 on
    work-builds.js). A dirty checkout or diverged branch is left alone —
    the server-side observation will record whatever is actually there, and a
    non-ff state is an operator problem this tool must not paper over.
    """
    root = Path(_canonical_submission_root(repo_root)).expanduser()
    _sync_resolved_repo(root)


def _sync_resolved_repo(root: Path) -> None:
    """Fast-forward an already-resolved submission checkout."""
    if not (root / ".git").exists():
        return
    fetched = subprocess.run(["git", "fetch", "origin", "--quiet"], cwd=root,
                             capture_output=True, text=True)
    if fetched.returncode != 0:
        return
    merged = subprocess.run(["git", "merge", "--ff-only", "origin/main",
                             "--quiet"], cwd=root,
                            capture_output=True, text=True)
    if merged.returncode != 0:
        print(f"WARN repo not fast-forwarded ({root}): "
              f"{(merged.stderr or '').strip()[:160]}")


def _post_push_canonical_handoff(push_root: Path, pushed_commit: str) -> int:
    """Advance the linked canonical clone after a push already succeeded."""
    try:
        handoff_pushed_commit(
            push_root, pushed_commit, state_root=STATE)
    except CanonicalCheckoutRefreshError as exc:
        print("REMOTE PUSH SUCCEEDED; canonical refresh FAILED: "
              f"{exc.code}: {exc.detail}")
        return 1
    return 0


def _drift_gate_modules() -> dict:
    """The literal drift-gate map, from its single server-side source."""
    from agentos.verification_preflight import DRIFT_GATES
    return DRIFT_GATES


def _drift_gate_base_failures(request: dict,
                              repo_root: Path = ROOT) -> list[str]:
    """Refuse to ship onto a base whose drift gates are already red.

    A red literal-pin suite on origin/main means main is undeployable for
    every spec regardless of what it touches (#369 parked continuous
    deployment for a day, 2026-08-02), so this runs unconditionally — the
    four suites cost ~0.7s total. Base health is environment truth like the
    stale-base check, not a server guard, so it stays client-side. A red
    module that is itself writable is waived: the repair mission must ship.
    """
    writable = [str(path) for path in
                (request.get("spec") or {}).get("writable_paths") or []]
    failures = []
    started = time.monotonic()
    ran = 0
    for module in sorted(_drift_gate_modules()):
        if not (repo_root / "tests" / f"{module}.py").is_file():
            continue
        if module == "test_panel_parity" and shutil.which("node") is None:
            print(f"WARN drift gate tests.{module} skipped: node not on "
                  "PATH (its harness re-executes placePanels under node)")
            continue
        try:
            proof = subprocess.run(
                [sys.executable, "-m", "unittest", f"tests.{module}"],
                cwd=repo_root, capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            failures.append(f"tests.{module} timed out after 120s")
            continue
        ran += 1
        if proof.returncode == 0:
            continue
        tail = (proof.stderr or proof.stdout or "").strip()[-200:]
        if f"tests/{module}.py" in writable:
            print(f"NOTE drift gate tests.{module} red on base but writable "
                  "by this spec; proceeding (repair mission)")
            continue
        failures.append(f"tests.{module} exit={proof.returncode}: {tail}")
    if not failures and ran:
        print(f"DRIFTGATE green modules={ran} "
              f"elapsed_seconds={time.monotonic() - started:.1f} "
              f"root={repo_root}")
    return failures


def surface_guards(request: dict, repo_root: Path = ROOT) -> list[str]:
    """Forbidding assertions covering the surfaces this spec may edit.

    An assertNotIn in the calibration tests is a recorded product decision,
    not a style rule: "visual-card" and "Use in Work" encode PR #214's
    ruling that Library is a Knowledge surface. A spec written from the
    design manifest (which still lists library-visuals) relitigated it and
    the work was reverted. Printing the guards at ship time puts the
    decisions in front of the author before an engine spends a run.
    """
    spec = request.get("spec") or {}
    paths = [str(p) for p in spec.get("writable_paths") or []]
    if not any(p.startswith("agentos/web/") for p in paths):
        return []
    guards = []
    for source in sorted(
            (repo_root / "tests").glob("test_work_calibration.py")):
        for number, line in enumerate(
                source.read_text().splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith(("self.assertNotIn(", "NOT(")):
                guards.append(f"{source.name}:{number} {stripped[:96]}")
    return guards


def _submission_request(request: dict) -> dict:
    """Bind an explicit executor only when the spec records why.

    ``execution_engine`` is an API/cockpit control, not fastlane spec
    authority.  Removing it keeps an executor-less owner spec on automatic
    routing; the canonicalizer reads a valid directive from the spec itself.
    """
    prepared = dict(request)
    prepared.pop("execution_engine", None)
    spec = prepared.get("spec")
    if not isinstance(spec, dict):
        return prepared
    prepared["spec"] = dict(spec)
    executor = spec.get("executor")
    if executor is None:
        return prepared
    if not isinstance(executor, str) or not executor.strip():
        raise SystemExit(
            "refusing to ship: spec executor must be a non-empty engine id")
    reason = spec.get("executor_reason")
    if not isinstance(reason, str) or not reason.strip():
        raise SystemExit(
            f"refusing to ship: spec executor {executor!r} requires a "
            "non-empty executor_reason")
    return prepared


#: POST /specs body fields, exactly the set the MCP submit_spec tool forwards.
_SPEC_BODY_PARAMS = ("spec", "repo_root", "execution_engine", "review_engine",
                     "actor", "role", "origin_idea")
#: Per-attempt client wait for POST /specs. Past it the submission is
#: ambiguous, and only a replay under the same Idempotency-Key resolves it.
SUBMIT_TIMEOUT = 300.0
IDEMPOTENCY_FILE = "fastlane-idempotency.json"


def _idempotency_path() -> Path:
    return STATE / IDEMPOTENCY_FILE


def _record_submission_key(digest: str, entry: dict) -> None:
    """Persist the key for one spec body digest before and after the POST."""
    path = _idempotency_path()
    try:
        keys = json.loads(path.read_text())
    except (OSError, ValueError):
        keys = {}
    if not isinstance(keys, dict):
        keys = {}
    keys[digest] = entry
    path.parent.mkdir(parents=True, exist_ok=True)
    scratch = path.with_name(path.name + ".tmp")
    scratch.write_text(json.dumps(keys, indent=2, sort_keys=True) + "\n")
    os.replace(scratch, path)


def _ambiguous_transport(exc: BaseException) -> bool:
    """A timeout or lost connection: the server may or may not have committed."""
    import http.client
    import urllib.error
    if isinstance(exc, urllib.error.HTTPError):
        return False
    if isinstance(exc, urllib.error.URLError):
        exc = exc.reason if isinstance(exc.reason, BaseException) else exc
    return isinstance(exc, (TimeoutError, ConnectionError,
                            http.client.RemoteDisconnected,
                            http.client.IncompleteRead))


def _submit_spec(request: dict) -> dict:
    """POST /specs under one Idempotency-Key, replaying once on a timeout.

    The MCP transport cannot carry headers (tools/mcpcall.py), so a client
    timeout there left a second ship free to create a second mission. Here
    one logical submission owns one random key, persisted under the state
    root by the body digest; a timeout or lost connection replays the
    identical bytes with that key exactly once, so the server returns the
    first outcome instead of executing again.
    """
    import hashlib
    import secrets
    import urllib.error
    import urllib.request
    body = {name: request[name] for name in _SPEC_BODY_PARAMS
            if request.get(name) is not None}
    data = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    key = secrets.token_hex(16)
    entry = {"key": key, "created_at": time.time(), "status": "pending"}
    _record_submission_key(digest, entry)

    def post():
        call = urllib.request.Request(
            f"{AGENT_API}/specs", data=data, method="POST", headers={
                "Authorization": f"Bearer {_agent_token()}",
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Idempotency-Key": key,
            })
        try:
            with urllib.request.urlopen(call, timeout=SUBMIT_TIMEOUT) as response:
                return (json.loads(response.read()),
                        response.headers.get("Idempotency-Replayed"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            _record_submission_key(digest, {**entry, "status": f"http_{exc.code}"})
            raise SystemExit(
                f"submit_spec failed (HTTP {exc.code}, Idempotency-Key {key}): "
                f"{detail}") from None

    try:
        view, marker = post()
        replayed = "no"
    except Exception as exc:
        if not _ambiguous_transport(exc):
            raise
        print(f"NOTE submit_spec {type(exc).__name__}: replaying once with "
              f"Idempotency-Key {key}")
        try:
            view, marker = post()
        except Exception as again:
            if not _ambiguous_transport(again):
                raise
            _record_submission_key(digest, {**entry, "status": "ambiguous"})
            raise SystemExit(
                f"submit_spec replay also failed ({again}); the mission may "
                f"exist. Check list_missions before reshipping (Idempotency-Key "
                f"{key}, body {digest}).") from None
        if marker is None:
            replayed = "unknown (server sent no Idempotency-Replayed marker)"
        else:
            replayed = "yes" if marker.strip().lower() == "true" else "no"
    print(f"SUBMITTED Idempotency-Key {key} replayed={replayed}")
    _record_submission_key(digest, {
        **entry, "status": "accepted", "replayed": replayed,
        "mission_id": view.get("mission_id") if isinstance(view, dict) else None,
    })
    return view


_TERMINAL_STATES = frozenset({
    "MERGED", "CANCELLED", "FAILED", "ALREADY_SATISFIED"})


def _active_duplicate(request: dict) -> dict | None:
    """An active mission with this spec's exact goal, or None.

    A re-run of ship on an unchanged spec created a duplicate mission on
    2026-09-25. A lookup failure never blocks shipping.
    """
    spec = request.get("spec")
    goal = spec.get("goal") if isinstance(spec, dict) else None
    if not isinstance(goal, str) or not goal.strip():
        return None
    try:
        page = mcp("list_missions", {"limit": "50"})
    except (SystemExit, Exception) as exc:
        print(f"NOTE duplicate check skipped: {exc}")
        return None
    for row in page.get("missions") or []:
        if (row.get("goal") == goal
                and row.get("state") not in _TERMINAL_STATES):
            return row
    return None


def ship(spec_path: str, *, allow_duplicate: bool = False) -> int:
    request = _submission_request(json.loads(Path(spec_path).read_text()))
    duplicate = None if allow_duplicate else _active_duplicate(request)
    if duplicate is not None:
        print(f"refusing to ship: mission {duplicate.get('mission_id')} with "
              f"the same goal is still {duplicate.get('state')}. Rerun with "
              "`ship --allow-duplicate` to submit it anyway.")
        return 2
    repo_root = request.get("repo_root")
    submission_root = ROOT
    if repo_root:
        submission_root = Path(
            _canonical_submission_root(repo_root)).expanduser()
        _sync_resolved_repo(submission_root)
    guards = surface_guards(request, submission_root)
    if guards:
        print(f"UI SURFACE GUARDS ({len(guards)} recorded decisions) — a spec "
              "that contradicts one will be reverted, not merged:")
        for guard in guards:
            print(f"  {guard}")
    reds = _drift_gate_base_failures(request, submission_root)
    if reds:
        raise SystemExit(
            "refusing to ship: drift gates already red on the canonical "
            "checkout at origin/main — main is undeployable, so this mission "
            "would merge onto a red gate. Land the repair first, or include "
            "the red test module in writable_paths so this mission carries "
            "the fix (burned: #369 episode, four reds in one landing, "
            "2026-08-02/03):\n  " + "\n  ".join(reds))
    view = _submit_spec(request)
    mission_id = view.get("mission_id")
    if view.get("state") != "SPEC_READY" or not mission_id:
        raise SystemExit(f"submit_spec did not reach SPEC_READY: {view}")
    print(f"SPEC_READY {mission_id}")

    shown = mcp("show_mission", {"mission_id": mission_id, "view": "full"})
    mission = shown.get("mission", shown)
    # The guard verdict is server truth: agentos/verification_preflight.py
    # runs at approve for every lane, and the SPEC_READY view carries the
    # same findings. ship only mirrors them — it never recomputes a guard —
    # so a client and the server can never diverge on what is shippable.
    findings = shown.get("preflight") or []
    blocking = [f for f in findings if f.get("severity") == "blocking"]
    for finding in findings:
        if finding not in blocking:
            print("NOTE preflight warning: "
                  f"{finding.get('message') or finding.get('code')}")
    if blocking:
        messages = [str(f.get("message") or f.get("code")) for f in blocking]
        mcp("cancel_mission", {
            "mission_id": mission_id,
            "reason": ("fastlane: server preflight reports blocking "
                       "findings: " + "; ".join(messages)),
        })
        raise SystemExit(
            "refusing to ship: the server's verification preflight reports "
            "blocking findings (approve would fail with this same verdict); "
            "mission cancelled — fix the spec and reship:\n  "
            + "\n  ".join(messages))
    digest = shown.get("mission_digest") or mission.get("digest")
    base = (mission.get("repository") or {}).get("base_commit")
    if not digest or not base:
        raise SystemExit("mission view lacks digest/base; refusing to approve")

    # submit_spec observes this same canonical checkout. A base behind
    # origin/main is fine while the moved commits are disjoint from the spec's
    # writable paths (merge-time composition handles movement); an overlap
    # would hand the engine a file another merge just rewrote, so cancel before
    # spending the run (burned once, 2026-07-31).
    subprocess.run(["git", "fetch", "origin", "--quiet"],
                   cwd=submission_root,
                   capture_output=True, text=True)
    tip = subprocess.run(["git", "rev-parse", "origin/main"],
                         cwd=submission_root,
                         capture_output=True, text=True).stdout.strip()
    if tip and base != tip:
        moved = subprocess.run(
            ["git", "diff", "--name-only", f"{base}..{tip}"],
            cwd=submission_root,
            capture_output=True, text=True).stdout.splitlines()
        writable = [str(p) for p in
                    (request.get("spec") or {}).get("writable_paths") or []]
        overlap = sorted({m for m in moved if any(
            m == w or m.startswith(w.rstrip("/") + "/") for w in writable)})
        if overlap:
            mcp("cancel_mission", {
                "mission_id": mission_id,
                "reason": ("fastlane: observed base "
                           f"{base[:9]} is behind origin/main {tip[:9]} and "
                           f"the movement touches writable paths {overlap}; "
                           "sync the canonical checkout and reship."),
            })
            raise SystemExit(
                f"stale base with writable-path overlap {overlap}; mission "
                "cancelled — fast-forward the canonical checkout the server "
                "observes, then reship")
        print(f"NOTE base {base[:9]} behind origin/main {tip[:9]}; "
              "movement disjoint from writable paths, proceeding")
    approved = mcp("approve_mission", {
        "mission_id": mission_id, "digest": digest, "base_commit": base,
        "actor": request.get("actor", "claude (fastlane)"),
    })
    if approved.get("state") != "APPROVED":
        raise SystemExit(f"approve did not land: {approved.get('state')}")
    print(f"APPROVED base={base[:9]} digest={digest[:23]}")

    try:
        mcp("start_run", {"mission_id": mission_id})
    except SystemExit:
        pass  # an interrupted client call cannot overrule graph truth
    state, trigger, blocked = latest_state(mission_id)
    if state in {"RUNNING", "VERIFYING", "REVIEWING", "DRAFT_READY"}:
        print(f"{state} {mission_id}")
        return 0
    if state in TERMINAL:
        print(f"{state} ({trigger}) {blocked[:120]}")
        return 1
    if state == "APPROVED":
        detail = f" — {blocked[:120]}" if blocked else ""
        print(f"APPROVED; start requested{detail}")
        print(f"watch with: tools/fastlane.py watch {mission_id}")
        return 0
    print(f"{state or 'UNKNOWN'} ({trigger}) {blocked[:120]}".rstrip())
    return 1


ASSURANCE_UNKNOWN = {"verification": "unknown", "review": "unknown"}

_WATCH_ASSURANCE_WORDS = {
    "passed": "passed",
    "failed": "failed",
    "approved": "approved",
    "blocked": "blocked",
    "skipped_fast_lane": "SKIPPED (fast lane)",
    "pending": "pending",
    "unknown": "unknown",
}


def _assurance_disposition(shown: dict) -> dict:
    """Verification/review assurance from the show_mission projection.

    Derived only from recorded graph facts the server already projects:
    the evidence.skipped dict (fast-lane skip truth, written by the
    server from agentos/build_product.py `_fast_path_skip_metadata`),
    evidence.passed, and the binding review payload's approve/blockers.
    `pending` means the server answered but the gate has recorded no
    disposition yet; `unknown` is reserved for an unreachable server
    (the caller substitutes ASSURANCE_UNKNOWN) — a monitoring snapshot
    never fabricates a verdict. A fast-lane mission whose gates were
    skipped must read SKIPPED, never blend into language implying a
    completed gate (the #583 failure shape).
    """
    evidence = shown.get("evidence") or {}
    skipped = evidence.get("skipped") or {}
    passed = evidence.get("passed")
    if skipped.get("verification") is True:
        verification = "skipped_fast_lane"
    elif passed is True:
        verification = "passed"
    elif passed is False:
        verification = "failed"
    else:
        verification = "pending"
    review = shown.get("review") or {}
    approve = review.get("approve")
    blockers = review.get("blockers") or []
    if skipped.get("review") is True:
        review_disposition = "skipped_fast_lane"
    elif approve is False or blockers:
        review_disposition = "blocked"
    elif approve is True:
        review_disposition = "approved"
    else:
        review_disposition = "pending"
    return {"verification": verification, "review": review_disposition}


def _assurance_segment(assurance: dict | None,
                       *, include_pending: bool = False) -> str:
    """Human-readable assurance segment for one watch observation.

    Empty until at least one gate's disposition is known, so an early
    observation is not noised with pending placeholders; terminal lines
    always carry it (include_pending), so a bare lifecycle label like
    MERGED never implies a completed gate on a fast-path mission.
    """
    if not assurance:
        return ""
    verification = _WATCH_ASSURANCE_WORDS.get(
        assurance.get("verification"), "unknown")
    review = _WATCH_ASSURANCE_WORDS.get(assurance.get("review"), "unknown")
    if not include_pending and verification == review == "pending":
        return ""
    return f"verification: {verification} - review: {review}"


def _run_binding(mission_id: str) -> dict | None:
    """run_id/run_dir/run_ids + assurance from the server's mission detail.

    Operator monitors bind to a run by id and directory; deriving the id
    from directory mtimes under runs/ guesses wrong whenever two missions
    interleave, so the binding comes from show_mission (the one server call
    `state` makes) instead. Exact fields used: the response's top-level
    `run_id` — the mission projection row's current run, updated on every
    transition that carries one, so the newest run wins — and each
    transition Event payload in `events`, which records its own `run_id`;
    the ordered, de-duplicated set of those is the mission's full run list.
    `run_dir` follows the runner's <state-root>/runs/<run_id> convention
    (agentos/service.py). The fields are null/empty when the mission has no
    run yet. The same one response also carries the assurance disposition
    (`evidence.skipped`, `evidence.passed`, binding review payload — see
    `_assurance_disposition`), so reporting the gates truthfully costs no
    second round-trip. When the server cannot be asked at all, None comes
    back and `state` keeps its legacy server-independent line — a
    monitoring snapshot reports what it knows; it never fails the way a
    guard would.
    """
    try:
        shown = mcp("show_mission", {"mission_id": mission_id, "view": "full"})
    except SystemExit:
        return None
    if not isinstance(shown, dict) or shown.get("error"):
        return None
    run_ids = []
    for event in shown.get("events") or []:
        if not isinstance(event, dict):
            continue
        event_run = event.get("run_id")
        if event_run and str(event_run) not in run_ids:
            run_ids.append(str(event_run))
    binding = {"run_id": None, "run_dir": None, "run_ids": run_ids}
    current = shown.get("run_id") or (run_ids[-1] if run_ids else None)
    if current:
        current = str(current)
        if current not in run_ids:
            run_ids.append(current)
        binding["run_id"] = current
        binding["run_dir"] = str(STATE / "runs" / current)
    binding["assurance"] = _assurance_disposition(shown)
    return binding


def watch(
    mission_id: str, *, poll_seconds: float = 15.0,
    observation_seconds: float = 60.0,
) -> int:
    """Observe until graph truth is terminal; elapsed time is never a verdict."""
    seen = None
    last_observation = 0.0
    while True:
        state, trigger, blocked = latest_state(mission_id)
        now = time.monotonic()
        changed = state != seen
        if changed or now - last_observation >= observation_seconds:
            seen = state
            last_observation = now
            stamp = time.strftime("%H:%M:%S")
            prefix = "" if changed else "watchdog · "
            binding = _run_binding(mission_id) or {}
            segment = _assurance_segment(
                binding.get("assurance"),
                include_pending=state in TERMINAL)
            print(
                f"{stamp} {prefix}{state} ({trigger}) {blocked[:100]}"
                f" run_id={binding.get('run_id') or '-'}"
                f" run_dir={binding.get('run_dir') or '-'}"
                f"{' ' + segment if segment else ''}".rstrip())
        if state in TERMINAL:
            return 0 if state in {"CANCELLED", "MERGED"} else 1
        time.sleep(poll_seconds)


def state(mission_id: str) -> int:
    """Print the current canonical mission state once, as one JSON line."""
    current, _trigger, blocked = latest_state(mission_id)
    if current is None:
        print(json.dumps({
            "state": None,
            "merged": False,
            "blocked_reason": "unknown mission",
            "run_id": None,
            "run_dir": None,
            "run_ids": [],
            "assurance": dict(ASSURANCE_UNKNOWN),
        }, separators=(",", ":")))
        return 1
    payload = {
        "state": current,
        "merged": current == "MERGED",
        "blocked_reason": blocked,
    }
    binding = _run_binding(mission_id)
    if binding is not None:
        payload.update(binding)
    payload.setdefault("assurance", dict(ASSURANCE_UNKNOWN))
    print(json.dumps(payload, separators=(",", ":")))
    return 0


def lineage(mission_id: str) -> int:
    """Print the mission's Event lineage as state, trigger, and actor."""
    from agentos.report_graph import open_report_connection
    with open_report_connection(STATE / 'graph.sqlite3') as conn:
        return _lineage(conn, mission_id)


def _lineage(conn, mission_id: str) -> int:
    rows = conn.execute(
        "SELECT payload FROM nodes WHERE type='Event'"
        " AND json_extract(payload,'$.mission')=?"
        " ORDER BY id", (mission_id,)).fetchall()
    if not rows:
        print(f"no events for mission {mission_id}", file=sys.stderr)
        return 1
    for row in rows:
        payload = json.loads(row[0])
        print("\t".join(str(payload.get(field) or "")
                        for field in ("state", "trigger", "actor")))
    return 0


def _readiness() -> tuple[str, str]:
    import urllib.request
    with urllib.request.urlopen(
            "http://127.0.0.1:4747/api/v1/readiness", timeout=10) as response:
        payload = json.loads(response.read())
    return (str((payload.get("build") or {}).get("commit") or "")[:8],
            str(payload.get("status") or ""))


def _readiness_failure_reason(exc: BaseException) -> str:
    """Bounded label for a failed readiness sample: the error class plus a
    short sanitized detail (the HTTP status when the server answered, the
    URLError reason or message otherwise) — never a bare blanket label."""
    import urllib.error
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTPError status={exc.code}"
    detail = " ".join(str(getattr(exc, "reason", exc) or exc).split())[:120]
    if not detail:
        return type(exc).__name__
    return f"{type(exc).__name__}: {detail}"


def deployed(
    target: str | None = None, *, poll_seconds: float = 30.0,
    observation_seconds: float = 60.0,
    readiness=None, sleep=None, confirm_delay_seconds: float = 2.0,
) -> int:
    """Observe deployment until ready or a real candidate-gate block exists."""
    if readiness is None:
        readiness = _readiness
    if sleep is None:
        sleep = time.sleep
    # One bounded confirmatory re-probe, well under the poll cadence: a
    # single failed sample is a transient observation and only a confirmed
    # failure may surface as `unreachable`.
    confirm_delay = min(confirm_delay_seconds, poll_seconds / 4)
    if target is None:
        target = subprocess.run(
            ["git", "rev-parse", "origin/main"], cwd=ROOT,
            capture_output=True, text=True, check=True).stdout.strip()
    target = target[:8]
    started = time.time()
    last_observation = 0.0
    while True:
        reason = ""
        try:
            commit, status = readiness()
        except Exception as first_exc:
            first_reason = _readiness_failure_reason(first_exc)
            sleep(confirm_delay)
            try:
                commit, status = readiness()
            except Exception as exc:
                commit, status = "", "unreachable"
                reason = _readiness_failure_reason(exc)
            else:
                print(f"watchdog · transient readiness observation "
                      f"({first_reason}); recovered on re-probe")
        # Prefix-match on the shorter of the two: an operator-typed 7-char
        # sha must still match the 8-char readiness commit (missed a live
        # deploy on 2026-07-31 by exactly this).
        width = min(len(commit), len(target))
        if width >= 7 and commit[:width] == target[:width] and status == "ready":
            print(f"DEPLOYED {target}")
            return 0
        block = gateblock(quiet=True, since=started)
        if block:
            print(f"DEPLOY-GATE-BLOCK {block[:200]}")
            return 2
        now = time.monotonic()
        if now - last_observation >= observation_seconds:
            last_observation = now
            print(
                f"watchdog · awaiting {target} "
                f"(live={commit or 'unreachable'} {status})"
                + (f" — {reason}" if reason else ""))
        sleep(poll_seconds)


def gateblock(*, quiet: bool = False, since: float | None = None) -> str:
    attestation = STATE / "continuous-deploy.json"
    try:
        state = json.loads(attestation.read_text())
        failure = state.get("failed_candidate") if isinstance(state, dict) else None
        if failure is not None:
            if (not isinstance(failure, dict)
                    or not isinstance(failure.get("detail"), str)
                    or not isinstance(failure.get("failed_at"), (int, float))):
                raise ValueError("invalid failed_candidate")
            if since is not None and failure["failed_at"] < since:
                return ""
            detail = failure["detail"]
            for key in ("failed_modules", "wedged_modules"):
                modules = failure.get(key)
                if (isinstance(modules, list) and modules
                        and all(isinstance(module, str) for module in modules)):
                    detail += f"; {key}=[{','.join(modules)}]"
            if not quiet:
                print(detail[:1200])
            return detail
    except (OSError, ValueError):
        pass

    log = STATE / "logs/continuous-deploy.log"
    try:
        # A block older than `since` belongs to a previous candidate — the
        # fix for it may already be merged. Reporting it as current made
        # `deployed` abort on a stale failure (observed 2026-07-30).
        if since is not None and log.stat().st_mtime < since:
            return ""
        tail = log.read_text()[-8000:]
    except OSError:
        return ""
    # Records are concatenated JSON objects and their `detail` strings
    # contain braces from quoted source, so scanning for the last "{" finds
    # a brace inside a string. Decode forward and keep the final record.
    decoder = json.JSONDecoder()
    index, record = 0, None
    while index < len(tail):
        if tail[index] != "{":
            index += 1
            continue
        try:
            candidate, end = decoder.raw_decode(tail, index)
        except ValueError:
            index += 1
            continue
        record, index = candidate, end
    if not isinstance(record, dict):
        return ""
    if record.get("status") != "error":
        return ""
    detail = str(record.get("detail") or "")
    if not quiet:
        print(detail[:1200])
    return detail


def _landing_lock(verb: str):
    """Blocking landing-lock acquisition for an operator landing verb.

    Returns the handle, or prints LANDING-LOCK BUSY (naming the holder)
    and returns None — refused BEFORE any compose/gate work is spent.
    """
    identity = landing_mod.repository_identity_for_root(ROOT, STATE)
    handle = landing_mod.acquire(
        identity, state_root=STATE,
        owner={"kind": "operator", "verb": verb}, blocking=True)
    if handle is None:
        record = (landing_mod.probe(STATE, identity).get("record") or {})
        print("LANDING-LOCK BUSY (held by "
              f"{record.get('kind', '?')} pid {record.get('pid', '?')} "
              f"since {record.get('acquired_at', '?')}); not composed")
    return handle


def landpr(number: str) -> int:
    handle = _landing_lock("landpr")
    if handle is None:
        return 2
    try:
        return _landpr_locked(number)
    finally:
        handle.release()


def _landpr_locked(number: str) -> int:
    """Use the same proved private composition as mergepr."""
    if not str(number).isdigit():
        print("landpr requires a PR number")
        return 2
    from tools.pr_landing import merge
    return merge(ROOT, number, ['--merge'], gate=_impacted_lane_gate)


def landmain() -> int:
    handle = _landing_lock("landmain")
    if handle is None:
        return 2
    try:
        return _landmain_locked()
    finally:
        handle.release()


def mergepr(number: str, extra: list[str] | None = None) -> int:
    """Gate and land the exact composed merge commit under the landing lock."""
    if not str(number).isdigit():
        # A flag here would silently retarget gh at the current branch's
        # PR (e.g. `mergepr --admin`); refuse anything but a PR number.
        print("mergepr requires a PR number as its first argument")
        return 2
    handle = _landing_lock("mergepr")
    if handle is None:
        return 2
    try:
        from tools.pr_landing import merge
        return _record_landing_result(lambda gate: merge(ROOT, number, extra, gate=gate))
    finally:
        handle.release()


def mergetrain(numbers: list[str], extra: list[str] | None = None) -> int:
    """Land several reviewed PRs as one gated candidate under the landing lock.

    Observed 2026-10-06/07: three reviewed drafts waited for three serialized
    30-40 minute gates, and one infrastructure red blocked the queue. The
    train composes every PR as its own merge commit (no squash, so proof
    ancestry holds) and runs the impacted-lane gate once over the whole range.
    """
    if not numbers or not all(str(number).isdigit() for number in numbers):
        print("mergetrain requires one or more PR numbers")
        return 2
    handle = _landing_lock("mergetrain")
    if handle is None:
        return 2
    try:
        from tools.pr_landing import merge_train
        return _record_landing_result(lambda gate: merge_train(ROOT, numbers, extra, gate=gate))
    finally:
        handle.release()


def _landmain_locked() -> int:
    """Confirm this branch's commits and use the mandatory private landing gate."""
    subprocess.run(["git", "fetch", "origin", "--quiet"], cwd=ROOT, check=True)
    listed = subprocess.run(["git", "log", "--format=%H", "origin/main..HEAD"],
                            cwd=ROOT, capture_output=True, text=True, check=True)
    return _landclean_locked(expected_commits=listed.stdout.split())


_landing_attempts = ContextVar("landing_attempts", default=None)


LANDING_RECORD_URL_VAR = "AGENTOS_LANDING_RECORD_URL"


def _publish_landing_record(record) -> None:
    """Hand a green landing record to the release host's agent API base named
    by AGENTOS_LANDING_RECORD_URL, so its deploy gate runs only what this
    landing did not prove. Never changes the landing result."""
    base = os.environ.get(LANDING_RECORD_URL_VAR, "").strip().rstrip("/")
    if not base or record.get("eligible") is not True:
        return
    import urllib.request
    request = urllib.request.Request(
        f"{base}/landing-records", method="POST", data=json.dumps({"record": record}).encode(),
        headers={"Authorization": f"Bearer {_agent_token()}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            print(f"landing record published to {base} ({response.status})", flush=True)
    except (OSError, ValueError) as exc:
        print(f"landing record not published to {base} ({type(exc).__name__}); "
              "the release gate runs its own checks.", flush=True)


def _finalize_landing_attempt(attempt, exit_code, basis=None):
    """Receipt storage must not change the observed push result."""
    from agentos.release_checks import record_landing_push
    try:
        record = record_landing_push(STATE, candidate=attempt["binding"]["head_commit"],
            tree=attempt["binding"]["tree"], record_id=attempt["record_id"], exit_code=exit_code,
            basis=basis)
    except Exception as exc:
        print(f"Landing receipt finalization failed ({type(exc).__name__}); deploy must run its checks.")
        return
    try:
        _publish_landing_record(record)
    except Exception as exc:
        print(f"landing record not published ({type(exc).__name__}: {exc}); the release gate runs its own checks.")


def _record_landing_result(land):
    """Finalize only the exact gated attempt after the landing reports success."""
    attempts = []
    context = _landing_attempts.set(attempts)
    result = 2
    try:
        result = land(_impacted_lane_gate)
        return result
    finally:
        _landing_attempts.reset(context)
        if attempts:
            _finalize_landing_attempt(attempts[-1], result)


def _native_landing_transport(clone, base_sha, head_sha, modules=None):
    try:
        options, environment = _prepare_native_landing_transport(clone, base_sha, head_sha, modules)
        if options:
            options = list(options)
            hold = str(STATE / "verification-evidence" / "landing" / f"{head_sha}.fly-hold.json")
            if "--fly-hold-path" in options:
                options[options.index("--fly-hold-path") + 1] = hold
            else:
                options.extend(["--fly-hold-path", hold])
        return options, environment
    except Exception as exc:
        print(f"Fly preparation unavailable ({type(exc).__name__}); native checks defer to deploy.")
        return [], None


def _prepare_native_landing_transport(clone, base_sha, head_sha, modules=None):
    """Prepare Fly even for one impacted native proof; keep posture handling shared.

    ``modules`` is an exact lane list (a lock-time re-gate) that replaces the
    impacted selection, so a small re-gate never prepares the wide transport.
    """
    from tools.pr_landing import gate_transport, image_stage
    from agentos.release_checks import candidate_scope, SMOKE_CHECKS
    from agentos.verification_preflight import landing_hazard_modules
    from agentos.deploy import Deployer, DeployConfig, FLY_GATE_IMAGE_VAR, FLY_GATE_APP_VAR, FLY_GATE_REGION_VAR
    from tools import release_browser_proof
    options, environment = gate_transport(clone, base_sha, head_sha, python=sys.executable,
                                          state=STATE, modules=modules)
    if options or os.environ.get("AGENTOS_LANDING_DEFER_NATIVE") == "1":
        return options, environment
    scope = ({"kind": "focused", "modules": list(modules)} if modules is not None
             else candidate_scope(clone, base_sha, head_sha))
    modules, _ = release_browser_proof.qualified_selection(scope.get("modules", []))
    hazards = landing_hazard_modules(str(clone))
    if scope.get("kind") != "focused" or not any(
            (name.startswith("tools/") or name.split(".")[0] in hazards)
            and name not in release_browser_proof.CHECKS
            and not any(name == smoke or name.startswith(smoke + ".") for smoke in SMOKE_CHECKS)
            for name in modules):
        return options, environment
    installer = runpy.run_path(str(clone / "tools/install-continuous-deploy.py"))
    defaults = installer["resolved_deploy_posture"](os.environ)
    names = (FLY_GATE_IMAGE_VAR, FLY_GATE_APP_VAR, FLY_GATE_REGION_VAR)
    prior = {name: os.environ.get(name) for name in names}
    try:
        for name in names:
            if name in defaults:
                os.environ.setdefault(name, defaults[name])
        deployer = Deployer(DeployConfig(repo=clone, python=Path(sys.executable), state_root=STATE))
        with image_stage(clone, head_sha) as stage:
            options, token = deployer._prepare_fly_gate(head_sha, stage)
        environment = deployer.gate_environment()
        if options:
            environment["FLY_API_TOKEN"] = token
        return options, environment
    finally:
        for name in names:
            saved = prior[name]
            if saved is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = saved


class LandingEnvironmentError(Exception):
    """The deploy job's environment could not be read for a landing gate."""


def _deploy_job_gate_environment() -> dict[str, str]:
    """The deploy job's EnvironmentVariables that its own gate child keeps.

    Deployer.gate_environment strips ambient AGENTOS_* (except GATE_ENV_PIN)
    and FLY_API_TOKEN from the gate child, and tools/test_gate.py scrubs
    AGENTOS_* again, so those plist keys are never forwarded here.
    """
    from agentos.deploy import GATE_ENV_PIN
    try:
        variables = plistlib.loads(DEPLOY_JOB_PLIST.read_bytes()).get("EnvironmentVariables")
    except (OSError, plistlib.InvalidFileException, ValueError, AttributeError) as exc:
        raise LandingEnvironmentError(f"{DEPLOY_JOB_PLIST}: {type(exc).__name__}") from exc
    if not isinstance(variables, dict) or not all(
            isinstance(name, str) and isinstance(value, str) for name, value in variables.items()):
        raise LandingEnvironmentError(f"{DEPLOY_JOB_PLIST}: EnvironmentVariables is not a string map")
    return {name: value for name, value in variables.items()
            if (not name.startswith("AGENTOS_") or name in GATE_ENV_PIN) and name != "FLY_API_TOKEN"}


#: Modules every landing gate runs in addition to the impacted selection.
MANDATORY_GATE_MODULES = ("test_mission_contract", "test_structure_ratchet_lane")


def _impacted_lane_gate(clone: Path, base_sha: str, head_sha: str, *,
                        modules: list[str] | None = None,
                        carry: dict | None = None) -> int:
    """Run bounded file-focused proof; process smoke remains deploy-owned.

    The verdict is recorded as a landing receipt bound to the exact commit
    and tree, so the deploy gate reruns only the checks this run did not
    prove. A run whose clone drifted is recorded red: it proved nothing.

    ``modules`` replaces the impacted selection with an exact lane list (the
    lock-time re-gate after main moved); ``carry`` is an earlier green verdict
    for the same commit set whose coverage the recorded receipt keeps.
    """
    from agentos.release_checks import landing_receipt_path, record_landing_receipt
    try:
        deploy_env = _deploy_job_gate_environment()
    except LandingEnvironmentError as exc:
        print(f"refusing landing: LANDING_ENV_UNAVAILABLE: {exc}")
        return 2
    options, environment = _native_landing_transport(clone, base_sha, head_sha, modules)
    environment = {**(os.environ if environment is None else environment), **deploy_env}
    print("landing gate environment from the deploy job: " + (", ".join(sorted(deploy_env)) or "none"))
    verdict_path = landing_receipt_path(STATE, head_sha).with_name("verdict.json")
    verdict_path.parent.mkdir(parents=True, exist_ok=True)
    selection = (["--base", base_sha] if modules is None else [])
    for name in (MANDATORY_GATE_MODULES if modules is None else modules):
        selection.extend(["--gate-module", name])
    command = [sys.executable, "-B", "tools/release_gate.py", "--focused",
               *selection, "--verdict-path", str(verdict_path)]
    if os.environ.get("AGENTOS_LANDING_DEFER_NATIVE") == "1":
        command.append("--defer-native")
    verdict_path.unlink(missing_ok=True)
    result = subprocess.run([*command, *options], cwd=clone, check=False, env=environment)
    identity = subprocess.run(["git", "show", "-s", "--format=%H %T", "HEAD"], cwd=clone,
                              capture_output=True, text=True, check=True).stdout.split()
    dirty = subprocess.run(["git", "status", "--porcelain"], cwd=clone,
                           capture_output=True, text=True, check=True).stdout.strip()
    try:
        verdict = json.loads(verdict_path.read_text())
    except (OSError, ValueError):
        verdict = None
    if carry is not None and isinstance(verdict, dict):
        verdict = _merge_verdicts(carry, verdict)
    settled = identity[:1] == [head_sha] and not dirty
    attempt = record_landing_receipt(STATE, candidate=head_sha, tree=identity[1] if len(identity) > 1 else "",
                           base_commit=base_sha, verdict=verdict if settled else None,
                           exit_code=result.returncode, python=sys.executable, contract_root=clone)
    attempts = _landing_attempts.get()
    if attempts is not None:
        attempts.append(attempt)
    if result.returncode == 0 and settled:
        return 0
    if not settled:
        print("refusing landing coverage: candidate changed during proof")
        return 3
    _attribute_red_lanes(clone, base_sha, head_sha, verdict_path)
    return 3


def _attribute_red_lanes(clone: Path, base_sha: str, head_sha: str, verdict_path: Path) -> None:
    """Name the composed commit (a train's PR) whose files each red lane proves.

    Evidence only: the gate's own verdict names the lanes, and each
    first-parent step of the composition owns the lanes its files impact.
    A lane no step owns (a gate-wide module) is reported as such.
    """
    try:
        verdict = json.loads(verdict_path.read_text())
    except (OSError, ValueError):
        print("RED GATE: no verdict evidence was recorded; nothing landed")
        return
    red = list(dict.fromkeys([*verdict.get("failed_modules", []), *verdict.get("wedged_modules", [])]))
    blockers = verdict.get("infrastructure_blockers") or []
    if blockers:
        print("RED GATE infrastructure blockers (not a code verdict): "
              + ", ".join(str(item) for item in blockers))
    if not red:
        return
    from agentos.release_checks import candidate_scope

    def git_output(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=clone, capture_output=True,
                              text=True, check=True).stdout.strip()

    owners = []
    try:
        for step in git_output("rev-list", "--first-parent", "--reverse", f"{base_sha}..{head_sha}").split():
            scope = candidate_scope(clone, git_output("rev-parse", f"{step}^"), step)
            owners.append((git_output("show", "-s", "--format=%s", step), set(scope.get("modules") or [])))
    except subprocess.CalledProcessError as error:
        print(f"RED LANES {', '.join(red)}: attribution unavailable ({error})")
        return
    for module in red:
        blamed = [subject for subject, modules in owners if module in modules]
        print(f"RED LANE {module}: " + ("; ".join(blamed) if blamed
                                        else "not attributable to one composed commit"))




def _git_out(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                          text=True, check=True).stdout.strip()


def landclean(*, expected_count: int | None = None,
              expected_commits: list[str] | None = None,
              override_reason: str | None = None,
              serial: bool = False) -> int:
    """Land this repo's unpushed commits; optimistic by default.

    The default composes and gates WITHOUT the landing lock, then takes the
    lock only to re-observe main and push (seconds). ``serial`` restores the
    whole-cycle lock for safety-boundary changes.
    """
    if override_reason is not None:
        print('landclean refused: required verification cannot be overridden')
        return 3
    if not serial:
        return _landclean_optimistic(expected_count=expected_count,
                                     expected_commits=expected_commits)
    handle = _landing_lock("landclean")
    if handle is None:
        return 2
    try:
        return _landclean_locked(
            expected_count=expected_count,
            expected_commits=expected_commits,
            override_reason=override_reason)
    finally:
        handle.release()


def _merges_of_main(commits: list[str]) -> list[str]:
    """Commits that merge main into the work branch: a later parent already on
    origin/main. The structure ratchet reads the first parent, so main's own
    ceiling raises then read as unauthorized growth (2026-09-01)."""
    found = []
    for commit in commits:
        parents = subprocess.run(
            ["git", "rev-list", "--parents", "-n", "1", commit], cwd=ROOT,
            capture_output=True, text=True, check=True).stdout.split()[2:]
        if any(subprocess.run(["git", "merge-base", "--is-ancestor", parent, "origin/main"],
                              cwd=ROOT, capture_output=True).returncode == 0 for parent in parents):
            found.append(commit)
    return found


def _confirmed_commits(expected_count: int | None,
                       expected_commits: list[str] | None) -> list[str] | int:
    """The exact unpushed commit set the caller confirmed, oldest first.

    Refuses to invent history: the caller must confirm the exact SHA set or
    the expected count, and the working tree must be clean. This prevents a
    shared checkout's unrelated commits or work-in-progress from being swept
    into a routine landing operation. An int is the refusal exit code
    (already printed).
    """
    subprocess.run(["git", "fetch", "origin", "--quiet"], cwd=ROOT, check=True)
    listed = subprocess.run(
        ["git", "log", "--format=%H", "origin/main..HEAD"], cwd=ROOT,
        capture_output=True, text=True, check=True)
    commits = [line for line in listed.stdout.split() if line]
    if not commits:
        print("nothing to land: HEAD has no commits ahead of origin/main")
        return 2
    commits.reverse()
    print(f"commits ahead of origin/main ({len(commits)}):")
    for commit in commits:
        subject = subprocess.run(
            ["git", "show", "-s", "--format=%s", commit], cwd=ROOT,
            capture_output=True, text=True, check=True).stdout.strip()
        print(f"  {commit} {subject}")
    merged = _merges_of_main(commits)
    if merged:
        print("refusing to land: " + ", ".join(merged) + " merge main into the work branch; "
              "rebase, or let the landing tool compose onto main")
        return 3

    if expected_count is not None and expected_commits is not None:
        print("refusing to land: confirm by count or SHA set, not both")
        return 3
    if expected_count is not None:
        confirmed = expected_count == len(commits)
        expectation = f"{expected_count} commit(s)"
    elif expected_commits is not None:
        normalized = []
        for expected in expected_commits:
            matches = [commit for commit in commits
                       if commit.startswith(expected.lower())]
            if len(matches) != 1:
                normalized = []
                break
            normalized.append(matches[0])
        confirmed = (len(normalized) == len(expected_commits)
                     and set(normalized) == set(commits))
        expectation = "SHA set " + ", ".join(expected_commits)
    else:
        confirmed = False
        expectation = "no confirmation"
    if not confirmed:
        print(f"refusing to land: {expectation} does not confirm the set "
              "shown above")
        return 3

    dirty = subprocess.run(
        ["git", "status", "--porcelain"], cwd=ROOT,
        capture_output=True, text=True, check=True).stdout.strip()
    if dirty:
        print("refusing to land: working tree modifications present\n"
              f"{dirty[:400]}")
        return 3
    print(f"landing confirmed {len(commits)} commit(s) via a pristine clone")
    return commits


def _pristine_clone(scratch: str) -> tuple[Path, str]:
    """A throwaway clone checked out at the current origin/main tip."""
    clone = Path(scratch) / "repo"
    subprocess.run(
        ["git", "clone", "--quiet", ROOT.as_posix(), clone.as_posix()],
        check=True)
    origin = _git_out(ROOT, "remote", "get-url", "origin")
    for argv in (
        ["git", "remote", "set-url", "origin", origin],
        ["git", "fetch", "--quiet", "origin", "main"],
        ["git", "checkout", "--quiet", "-B", "main", "FETCH_HEAD"],
    ):
        subprocess.run(argv, cwd=clone, check=True)
    return clone, origin


def _compose(clone: Path, commits: list[str], base_sha: str) -> str | None:
    """Compose the confirmed commits onto the clone's HEAD; None on conflict."""
    fast_forward = subprocess.run(
        ["git", "merge-base", "--is-ancestor", base_sha, commits[-1]],
        cwd=clone, capture_output=True, text=True,
    ).returncode == 0
    direct_commits = (
        subprocess.run(
            ["git", "rev-list", "--reverse",
             f"{base_sha}..{commits[-1]}"],
            cwd=clone, capture_output=True, text=True, check=True,
        ).stdout.split()
        if fast_forward else []
    )
    if fast_forward and direct_commits == commits:
        # Preserve exact commit identities on an ordinary fast-forward.
        # Rewriting them with cherry-pick -x breaks evidence whose source
        # provenance intentionally names an earlier commit in this chain.
        picked = subprocess.run(
            ["git", "reset", "--hard", commits[-1]], cwd=clone,
            capture_output=True, text=True)
        print("composition is a direct fast-forward; preserving exact "
              "commit identities")
    else:
        picked = subprocess.run(
            ["git", "cherry-pick", "-x", *commits], cwd=clone,
            capture_output=True, text=True)
    if picked.returncode != 0:
        print("CHERRY-PICK-CONFLICT — resolve on origin/main by hand\n"
              + (picked.stderr or picked.stdout).strip()[:600])
        return None
    return _git_out(clone, "rev-parse", "HEAD")


def _settled_for_push(clone: Path, composed_sha: str, origin: str) -> bool:
    """The lanes just ran with write access to this clone. Pushing anything
    but the exact confirmed composition would launder a test's side effects
    into main, so re-observe before push."""
    settled = _git_out(clone, "rev-parse", "HEAD")
    if settled != composed_sha:
        print("refusing to land: the clone's HEAD moved during the "
              f"impacted-lane gate ({composed_sha[:12]} → "
              f"{settled[:12]}); a lane mutated the push clone")
        return False
    dirty = _git_out(clone, "status", "--porcelain")
    destinations = subprocess.run(
        ["git", "remote", "get-url", "--push", "--all", "origin"], cwd=clone,
        capture_output=True, text=True, check=True).stdout.splitlines()
    if dirty or destinations != [origin]:
        print("refusing to land: verification changed the checkout or push destination")
        return False
    return True


def _push_composition(clone: Path, composed_sha: str, basis: dict) -> int:
    """Push the gated composition; the release record carries ``basis``."""
    value = os.environ.get("AGENTOS_LANDING_DEADLINE")
    if value is not None:
        try:
            deadline = float(value)
        except ValueError:
            deadline = float("nan")
        if not math.isfinite(deadline) or time.time() >= deadline:
            print("refusing landing: landing deadline is invalid or expired; nothing pushed")
            return 2
    pushed = subprocess.run(
        ["git", "push", "--quiet", "origin", f"{composed_sha}:refs/heads/main"], cwd=clone,
        capture_output=True, text=True)
    from agentos.release_checks import landing_receipt_path
    try:
        attempt = json.loads(landing_receipt_path(STATE, composed_sha).read_text())
    except (OSError, ValueError):
        attempt = None
    if attempt is not None:
        _finalize_landing_attempt(attempt, pushed.returncode, basis=basis)
    if pushed.returncode != 0:
        # Git's own words tell a moved main from a refused or failed push
        # (2026-11-04: a GitHub error read as a race while main stood still).
        said = " ".join(pushed.stderr.split())[-300:]
        print("PUSH-RACE; candidate not pushed. Inspect moved main and "
              "invoke landclean again only for a deliberate new candidate."
              + (f" git push said: {said}" if said else ""))
        return 2
    head = _git_out(clone, "rev-parse", "HEAD")
    print(f"PUSHED {head[:12]}")
    return _post_push_canonical_handoff(clone, head)


def _landclean_locked(*, expected_count: int | None = None,
                      expected_commits: list[str] | None = None,
                      override_reason: str | None = None) -> int:
    """Compose this repo's unpushed commits in a PRISTINE clone, then push.

    Two lessons from 2026-07-31, both of which cost hours:

    * ``~/agent-os-v1`` is shared with sibling Claude sessions whose
      uncommitted work-in-progress silently reddens shards. A gate run
      there measures their tree, not your commits. So the gate must run
      on a throwaway clone containing origin/main plus exactly the
      commits being landed. So composition must happen in a throwaway clone.
    * Landing proves the composed commit through its impacted checks and both
      mandatory ratchets. Continuous deployment remains the authority for
      changing the live service and runs its own release gate.
    A push race changes repository truth and stops; a later invocation may
    compose a new candidate deliberately, but this invocation never retries or
    silently rebases.
    """
    if override_reason is not None:
        print('landclean refused: required verification cannot be overridden')
        return 3
    return _landclean_cycle(expected_count, expected_commits, _push_serial)


def _landclean_optimistic(*, expected_count: int | None = None,
                          expected_commits: list[str] | None = None) -> int:
    """Gate off the lock; take the lock only to re-observe main and push.

    Seven workers landing on 2026-10-12 spent about an hour retrying
    LANDING-LOCK BUSY because every landing held the lock through its
    5-15 minute gate. Here the lock covers only: fetch, compare main's tip
    with the one the gate observed, and push. When main moved, the commit
    set is recomposed onto the new tip and only the lanes the delta and the
    candidate both impact run again (plus the mandatory gate modules).
    """
    return _landclean_cycle(expected_count, expected_commits, _land_under_lock)


def _landclean_cycle(expected_count, expected_commits, finish) -> int:
    """Confirm, clone, compose and gate; ``finish`` pushes (serial) or
    takes the lock, re-observes main and pushes (optimistic)."""
    commits = _confirmed_commits(expected_count, expected_commits)
    if isinstance(commits, int):
        return commits
    with tempfile.TemporaryDirectory(prefix="agentos-landclean-") as scratch:
        clone, origin = _pristine_clone(scratch)
        base_sha = _git_out(clone, "rev-parse", "HEAD")
        composed_sha = _compose(clone, commits, base_sha)
        if composed_sha is None:
            return 3
        print(f"gate: main observed at {base_sha[:12]}, candidate {composed_sha[:12]}")
        gated = _impacted_lane_gate(clone, base_sha, composed_sha)
        if gated != 0:
            return gated
        if not _settled_for_push(clone, composed_sha, origin):
            return 3
        return finish(clone, origin, commits, base_sha, composed_sha)


def _push_serial(clone: Path, origin: str, commits: list[str],
                 base_sha: str, composed_sha: str) -> int:
    return _push_composition(clone, composed_sha, {
        "mode": "serial", "observed_main": {"off_lock": None, "under_lock": base_sha},
        "regate": {"kind": "none", "reason": "whole cycle under the lock"}})


def _land_under_lock(clone: Path, origin: str, commits: list[str],
                     base_sha: str, composed_sha: str) -> int:
    """The only step under the landing lock: re-observe main, then push."""
    handle = _landing_lock("landclean")
    if handle is None:
        return 2
    try:
        subprocess.run(["git", "fetch", "--quiet", "origin", "main"], cwd=clone, check=True)
        current = _git_out(clone, "rev-parse", "FETCH_HEAD")
        basis = {"mode": "optimistic",
                 "observed_main": {"off_lock": base_sha, "under_lock": current},
                 "off_lock_gate": {"base": base_sha, "candidate": composed_sha,
                                   "verdict": str(_verdict_path(composed_sha))}}
        if current == base_sha:
            print(f"main unchanged since the off-lock gate ({base_sha[:12]}); pushing it")
            basis["regate"] = {"kind": "none", "reason": "main unchanged"}
            return _push_composition(clone, composed_sha, basis)
        return _land_recomposed(clone, origin, commits, base_sha, composed_sha, current, basis)
    finally:
        handle.release()


def _land_recomposed(clone: Path, origin: str, commits: list[str], base_sha: str,
                     composed_sha: str, current: str, basis: dict) -> int:
    """Main moved under the off-lock gate: recompose, re-gate the overlap, push."""
    subprocess.run(["git", "checkout", "--quiet", "-B", "main", "FETCH_HEAD"], cwd=clone, check=True)
    recomposed = _compose(clone, commits, current)
    if recomposed is None:
        return 3
    plan = _regate_plan(clone, base_sha, current, recomposed)
    delta = plan.pop("delta")
    print(f"main moved {base_sha[:12]} → {current[:12]} ({len(delta)} commit(s)) during the "
          f"off-lock gate; recomposed as {recomposed[:12]}; re-gate: {plan['kind']} ({plan['reason']})")
    basis["delta_commits"] = delta
    basis["regate"] = {**plan, "candidate": recomposed, "verdict": str(_verdict_path(recomposed))}
    carried = _read_verdict(_verdict_path(composed_sha))
    if plan["kind"] == "skipped":
        from agentos.release_checks import record_landing_receipt
        tree = _git_out(clone, "rev-parse", "HEAD^{tree}")
        record_landing_receipt(STATE, candidate=recomposed, tree=tree, base_commit=current,
                               verdict=carried, exit_code=0, python=sys.executable,
                               contract_root=clone)
    else:
        gated = _impacted_lane_gate(clone, current, recomposed,
                                    modules=plan.get("modules"), carry=carried)
        if gated != 0:
            return gated
    if not _settled_for_push(clone, recomposed, origin):
        return 3
    return _push_composition(clone, recomposed, basis)


def _regate_plan(clone: Path, base_sha: str, current: str, recomposed: str) -> dict:
    """Which lanes the lock-time re-gate must run after main moved.

    The delta (what landed in between) and the candidate each impact a lane
    set under the same selector the gate uses. Lanes only the candidate
    impacts were proved off the lock and the delta cannot change them; lanes
    only the delta impacts were proved by the delta's own landing. The
    overlap is what must run again, with the mandatory gate modules.
    """
    delta = subprocess.run(["git", "rev-list", "--reverse", f"{base_sha}..{current}"],
                           cwd=clone, capture_output=True, text=True, check=True).stdout.split()
    if subprocess.run(["git", "merge-base", "--is-ancestor", base_sha, current],
                      cwd=clone, capture_output=True, text=True).returncode != 0:
        return {"kind": "full", "reason": "main history rewritten", "delta": delta}
    from agentos.release_checks import candidate_scope
    scopes = {"delta": candidate_scope(clone, base_sha, current),
              "candidate": candidate_scope(clone, current, recomposed)}
    for label, scope in scopes.items():
        if scope.get("kind") != "focused":
            return {"kind": "full", "delta": delta,
                    "reason": f"{label} scope is {scope.get('kind')}: {scope.get('reason')}"}
    candidate_lanes = set(scopes["candidate"]["modules"]) | set(MANDATORY_GATE_MODULES)
    common = sorted(candidate_lanes & set(scopes["delta"]["modules"]))
    if not common:
        return {"kind": "skipped", "delta": delta,
                "reason": "delta and candidate impact no common lane",
                "delta_lanes": sorted(scopes["delta"]["modules"]),
                "candidate_lanes": sorted(candidate_lanes)}
    return {"kind": "focused", "delta": delta, "reason": "common lanes " + ", ".join(common),
            "modules": list(dict.fromkeys([*common, *MANDATORY_GATE_MODULES]))}


def _verdict_path(head_sha: str) -> Path:
    from agentos.release_checks import landing_receipt_path
    return landing_receipt_path(STATE, head_sha).with_name("verdict.json")


def _read_verdict(path: Path) -> dict | None:
    try:
        verdict = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return verdict if isinstance(verdict, dict) else None


def _merge_verdicts(prior: dict, current: dict) -> dict:
    """Coverage for a recomposed candidate: the off-lock rows, then the
    re-gate's rows last so they override every lane it ran again."""
    merged = {**current}
    merged["checks"] = [*(prior.get("checks") or []),
                        *((prior.get("rerun") or {}).get("checks") or []),
                        *(current.get("checks") or [])]
    for key in ("executed_checks", "required_checks", "deferred_checks",
                "failed_modules", "wedged_modules"):
        merged[key] = list(dict.fromkeys([*(prior.get(key) or []), *(current.get(key) or [])]))
    merged["qualified_test_routes"] = [*(prior.get("qualified_test_routes") or []),
                                       *(current.get("qualified_test_routes") or [])]
    merged["passed"] = prior.get("passed") is True and current.get("passed") is True
    merged["complete"] = prior.get("complete") is True and current.get("complete") is True
    return merged


def refreshclis() -> int:
    """Re-vendor engine CLI help, then land it through `landclean`.

    grok in particular auto-updates on its own schedule, so this drift is
    routine rather than exceptional: three separate refresh-and-land
    cycles were hand-run on 2026-07-31 alone. Nothing is committed when
    the vendored bytes are unchanged.
    """
    rendered = subprocess.run(
        [sys.executable, "tools/vendor_cli_docs.py"], cwd=ROOT,
        capture_output=True, text=True)
    if rendered.returncode != 0:
        print("re-vendor failed:\n" + (rendered.stderr or "").strip()[:400])
        return 1
    changed = subprocess.run(
        ["git", "status", "--porcelain", "corpus/clis"], cwd=ROOT,
        capture_output=True, text=True, check=True).stdout.strip()
    if not changed:
        print("CLI docs already current")
        return 0
    subprocess.run(["git", "add", "corpus/clis"], cwd=ROOT, check=True)
    subprocess.run(
        ["git", "commit", "--quiet", "-m",
         "corpus: re-vendor engine CLI help (routine upstream drift)"],
        cwd=ROOT, check=True)
    created = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=ROOT,
        capture_output=True, text=True, check=True).stdout.strip()
    return landclean(expected_commits=[created])


def parityproof() -> int:
    """Run the full containment proof in the canonical submission checkout."""
    canonical = Path(_canonical_submission_root(str(ROOT))).expanduser()
    started = time.monotonic()
    proof = subprocess.run(
        [sys.executable, "-m", "unittest", "tests.test_containment_parity"],
        cwd=canonical,
        env={**os.environ, "AGENTOS_PARITY_PROOF": "1"},
    )
    elapsed = time.monotonic() - started
    load = os.getloadavg()
    print(
        f"PARITYPROOF exit={proof.returncode} "
        f"load_average={load[0]:.2f}/{load[1]:.2f}/{load[2]:.2f} "
        f"elapsed_seconds={elapsed:.1f} canonical_root={canonical}"
    )
    return proof.returncode


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    command, rest = argv[1], argv[2:]
    if command == "ship" and rest:
        allow = "--allow-duplicate" in rest
        paths = [item for item in rest if item != "--allow-duplicate"]
        if len(paths) == 1:
            return ship(paths[0], allow_duplicate=allow)
    if command == "state" and len(rest) == 1:
        return state(rest[0])
    if command == "lineage" and len(rest) == 1:
        return lineage(rest[0])
    if command == "watch" and rest:
        return watch(rest[0])
    if command == "deployed":
        return deployed(rest[0] if rest else None)
    if command == "landpr" and rest:
        return landpr(rest[0])
    if command == "mergepr" and rest:
        return mergepr(rest[0], rest[1:])
    if command == "mergetrain" and rest:
        return mergetrain([item for item in rest if item.isdigit()],
                          [item for item in rest if not item.isdigit()])
    if command == "gateblock":
        return 0 if gateblock() == "" else 1
    if command == "groom" and not rest:
        return groom()
    if command == "landmain":
        return landmain()
    if command == "landclean":
        override_reason = None
        serial = "--serial" in rest
        rest = [arg for arg in rest if arg != "--serial"]
        deadlines = [arg for arg in rest if arg.startswith("--deadline=")]
        if deadlines:
            try:
                deadline = float(deadlines[0].split("=", 1)[1])
            except ValueError:
                deadline = float("nan")
            if len(deadlines) != 1 or not math.isfinite(deadline) or deadline <= time.time():
                print("landclean deadline is invalid or expired")
                return 2
            os.environ["AGENTOS_LANDING_DEADLINE"] = str(deadline)
            rest = [arg for arg in rest if not arg.startswith("--deadline=")]
        for at, arg in enumerate(rest):
            if arg.startswith("--override="):
                override_reason = arg[len("--override="):]
                rest = rest[:at] + rest[at + 1:]
                break
            if arg == "--override":
                if at + 1 >= len(rest) or rest[at + 1].startswith("--"):
                    print("landclean --override requires a reason string")
                    return 2
                override_reason = rest[at + 1]
                rest = rest[:at] + rest[at + 2:]
                break
        if override_reason is not None and not override_reason.strip():
            print("landclean --override requires a reason string")
            return 2
        if len(rest) == 2 and rest[0] == "--expect":
            try:
                expected = int(rest[1])
            except ValueError:
                print("landclean --expect requires a non-negative integer")
                return 2
            if expected < 0:
                print("landclean --expect requires a non-negative integer")
                return 2
            return landclean(expected_count=expected,
                             override_reason=override_reason, serial=serial)
        if rest and "--expect" not in rest:
            return landclean(expected_commits=rest,
                             override_reason=override_reason, serial=serial)
        print(__doc__)
        return 2
    if command == "refreshclis":
        return refreshclis()
    if command == "parityproof" and not rest:
        return parityproof()
    print(__doc__)
    return 2


if __name__ == "__main__":
    ensure_native_driver([str(Path(__file__).resolve()), *sys.argv[1:]])
    raise SystemExit(main(sys.argv))
