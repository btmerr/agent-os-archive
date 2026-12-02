#!/usr/bin/env python3
"""Operator process rails: four hand-rolled-bash failures, mechanized.

Each subcommand encodes a procedure that operator sessions repeated by
hand this week and got wrong. The correct way becomes the only way.

    tools/operator.py prove <worktree> <module...>
        Run test modules with a restricted process environment and disposable
        state root. This is not an OS sandbox. Print the output tail and exit
        with the child's REAL exit code. Kills the failure where a piped
        tail ate the exit status and a red lane was committed.

    tools/operator.py land <worktree> [--expect N] [--delivers IDEA_ID]
                           [--serial] [--foreground] [--queue]
        Durably retain the exact clean commit set for the host-local worker.
        The worker hands the full unpushed SHA list to
        `tools/fastlane.py landclean`, the sole push/gate authority.
        --strict-prelanding with --foreground optionally runs local proofs
        first and refuses to compose on failure.
        --delivers retires the declared origin idea
        through the canonical MCP operation only after landclean succeeds,
        citing the landed commit set; a failed landing never retires, and
        a failed post-landing retirement is a real, retryable nonzero exit.
        Admission returns at once. --queue explicitly selects this default;
        --foreground performs one synchronous attempt for the worker or operator.

    tools/operator.py drain [--once] [--wait SECONDS]
        Land queued requests in order through the ordinary land path, one
        at a time; write results/<id>.json (PUSHED commit, or the refusal
        with the output tail naming the red lane) and print it. A request
        with a retained candidate that changed is refused. Busy locks persist
        as due-time waits; interrupted effects require exact recovery evidence.

    tools/operator.py audit <path-or-symbol...> [--repo <root>]
        Answer "does this exist / what is it" from origin/main only,
        never from a working tree. Kills the failure where a stale
        checkout produced wrong audit conclusions.

    tools/operator.py answer <decision_id> <choice> [--retries N]
        answer_decision through tools/mcpcall.py with a retry loop,
        because deploy restarts race answers routinely. An error of
        decision.already_answered is success.

    tools/operator.py inspect [--repo <root>]
        One bounded read-only diagnosis bundle: origin/main authority,
        deployed commit and gate state, deploy lag, readiness, open
        decisions, active missions, dirty-tree count. The mandatory
        first move of a production repair — kills the fifteen minutes
        of by-hand observability archaeology every incident restarted
        with. Never mutates anything.

    tools/operator.py preflight <path...>
        Classify an intended repair surface BEFORE editing: exit 0
        DIRECT_REPAIR_ALLOWED, 2 PROTECTED_BOUNDARY (guarded paths — the
        invariants ceremony applies), 1 when policy could not be observed.
        Unbound local deploy records remain diagnostic context. Each
        non-zero verdict names the exact rule, its mechanical
        enforcement, and the smallest step that clears it. Advisory:
        enforcement itself stays in the service and the deploy gate.

    tools/operator.py core-sql <sql>
    tools/operator.py stack-dump <worker|brain|serve>
    tools/operator.py codex-login <host> --app APP --machine ID
        Core and Fly worker operations from tools/operator_core.py: a
        read-only query through the aos_readonly login, every thread's
        stack of a core process, and a held, requalified Codex device
        login. docs/runbooks/ says when to use each.

Subprocess invocations go through module-level seams (run_unittest,
run_prelanding, run_landclean, run_mcpcall, fetch_api) so tests can monkeypatch them,
matching how tools/fastlane.py is tested.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Same rule as tools/hooks/session_guard.py: the shared checkout itself is
# off-limits for test runs; its .claude/worktrees/** are fine.
SHARED_CHECKOUT = "~/agent-os-v1"
WORKTREES_SUBPATH = (".claude", "worktrees")

PROVE_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
PROVE_TAIL_LINES = 15
RETRY_DELAY_SECONDS = 30
#: Failure shapes worth retrying: the serve was restarting under the call.
RETRYABLE_MARKERS = (
    "connection refused",
    "connection reset",
    "connection closed",
    "remote end closed",
    "broken pipe",
    "no rpc response",
)
#: File suffixes that make an audit argument path-shaped rather than a
#: symbol; a bare dotted name like MissionService.run stays a symbol.
PATH_SUFFIXES = {
    ".py", ".json", ".md", ".sh", ".js", ".css", ".html", ".txt",
    ".yml", ".yaml", ".plist", ".swift", ".env",
}

# The serving Agent OS is the Fly core (jammy's local serve is fenced since
# 2026-10-12); AGENTOS_SERVE_BASE points these reads anywhere else.
SERVE_BASE = os.environ.get("AGENTOS_SERVE_BASE") or "https://agentos-core.example.ts.net"
HOST_TOOLCHAIN_ROOT = Path("~/.local/state/agent-os-v1").expanduser()
STATE_DIR = Path(os.environ.get("AGENTOS_STATE_ROOT") or str(HOST_TOOLCHAIN_ROOT)).expanduser()
# The gate Python (postgres-python venv) carries the PostgreSQL driver the
# native unittest modules need; plain python3 is the fallback elsewhere.
PROVE_PYTHON = (str(HOST_TOOLCHAIN_ROOT / "postgres-python" / "bin" / "python")
                if (HOST_TOOLCHAIN_ROOT / "postgres-python" / "bin" / "python").is_file() else sys.executable)
TERMINAL_MISSION_STATES = {"MERGED", "CANCELLED", "FAILED"}


# -- subprocess seams (tests monkeypatch these) --------------------------

def run_unittest(argv: list[str], *, cwd: str,
                 env: dict[str, str]) -> subprocess.CompletedProcess:
    """Spawn the unittest child with the supplied environment; no shell."""
    return subprocess.run(
        argv, cwd=cwd, env=env, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True)


def run_landclean(worktree: Path, shas: list[str],
                  serial: bool = False, *, deadline: float | None = None) -> int:
    """Invoke the worktree's own landclean; it stays the sole authority."""
    done = subprocess.run(
        ["python3", "tools/fastlane.py", "landclean", *shas,
         *(["--serial"] if serial else []),
         *([f"--deadline={deadline}"] if deadline is not None else [])],
        cwd=worktree, env={**os.environ, **({"AGENTOS_LANDING_DEADLINE": str(deadline)}
                                         if deadline is not None else {})})
    return done.returncode


def run_prelanding(worktree: Path, base: str) -> int:
    """Fail-fast local proofs from the worktree's own release gate, under
    the gate Python that landclean re-execs into for native proofs."""
    from tools.fastlane import LandingEnvironmentError, _deploy_job_gate_environment
    try:
        job_environment = _deploy_job_gate_environment()
    except LandingEnvironmentError as exc:
        print(f"refusing landing: LANDING_ENV_UNAVAILABLE: {exc}", flush=True)
        return 2
    done = subprocess.run(
        [PROVE_PYTHON, "-B", "tools/release_gate.py", "--prelanding",
         "--base", base], cwd=worktree, env={**os.environ, **job_environment})
    return done.returncode


def run_mcpcall(arguments: dict) -> subprocess.CompletedProcess:
    """One answer_decision call through the canonical MCP client. Runs tools/mcpcall.py as a subprocess from the repository root with JSON-encoded arguments, captures stdout and stderr as text, and returns subprocess.CompletedProcess without raising on a nonzero exit, so callers must inspect returncode."""
    return subprocess.run(
        [sys.executable, "tools/mcpcall.py", "answer_decision",
         json.dumps(arguments)],
        cwd=ROOT, capture_output=True, text=True)


def run_retire_idea(arguments: dict) -> subprocess.CompletedProcess:
    """One retire_idea call through the canonical MCP client. Runs tools/mcpcall.py as a subprocess from the repository root with JSON-encoded arguments, captures stdout and stderr as text, and returns subprocess.CompletedProcess without raising on a nonzero exit, so callers must inspect returncode."""
    return subprocess.run(
        [sys.executable, "tools/mcpcall.py", "retire_idea",
         json.dumps(arguments)],
        cwd=ROOT, capture_output=True, text=True)


def fetch_api(route: str, *, auth: bool = True, timeout: float = 10.0):
    """One GET against the local serve; parsed JSON.

    auth=False for browser-API routes (/api/v1/*): they refuse the
    agent Bearer token, which the agent routes require.
    """
    import urllib.request
    headers = {}
    if auth:
        token = (STATE_DIR / "agent-token").read_text().strip()
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(SERVE_BASE + route, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


# -- shared helpers ------------------------------------------------------

def _git(root: Path, *args: str,
         check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=root, capture_output=True,
                          text=True, check=check)


def _git_out(root: Path, *args: str) -> str:
    return _git(root, *args).stdout.strip()


def _inside_shared_checkout(path: Path) -> bool:
    """True when path is the shared checkout or inside it, except its
    .claude/worktrees/** (same rule as tools/hooks/session_guard.py)."""
    shared = Path(SHARED_CHECKOUT).expanduser().resolve()
    worktrees = shared.joinpath(*WORKTREES_SUBPATH)
    try:
        path.relative_to(worktrees)
        return False
    except ValueError:
        pass
    return path == shared or shared in path.parents


# -- prove ---------------------------------------------------------------

def prove(worktree: str, modules: list[str]) -> int:
    """Run tests with disposable state and return the child's actual exit code."""
    root = Path(worktree).expanduser().resolve()
    if _inside_shared_checkout(root):
        print(f"refusing: {root} is the shared checkout "
              f"{SHARED_CHECKOUT} — sibling sessions' uncommitted WIP "
              "reddens shards there. Run against a worktree or clone.")
        return 2
    if not root.is_dir():
        print(f"refusing: {root} is not a directory")
        return 2
    state_root = tempfile.mkdtemp(prefix="operator-prove-")
    env = {
        "HOME": os.environ.get("HOME", ""),
        "PATH": PROVE_PATH,
        "PYTHONPATH": f"{root}:{root}/tests",
        "PYTHONFAULTHANDLER": "1",
        "AGENTOS_STATE_ROOT": state_root,
        "AGENTOS_DISK_FLOOR_BYTES": "0",
    }
    completed = run_unittest(
        [PROVE_PYTHON, "-B", "-m", "unittest", *modules],
        cwd=str(root), env=env)
    output_path = Path(state_root) / "proof.log"
    output_path.write_text(completed.stdout or "", encoding="utf-8")
    output_path.chmod(0o600)
    print(f"FULL_OUTPUT={output_path}")
    lines = (completed.stdout or "").splitlines()
    for line in lines[-PROVE_TAIL_LINES:]:
        print(line)
    # The one line that matters: the child's REAL exit status, never a
    # pipe tail's. This process exits with the same code.
    print(f"REAL_EXIT={completed.returncode}")
    return completed.returncode


# -- land ----------------------------------------------------------------



def land(worktree: str, expect: int | None = None,
         delivers: str | None = None, skip_prelanding: bool = False,
         serial: bool = False, queue: bool = False,
         commits: list[str] | None = None, deadline: float | None = None,
         max_attempts: int = 100, strict_prelanding: bool = False) -> int:
    """Delegate the requested commits to landclean without extra commits.

    landclean gates off the landing lock and holds it only to re-observe
    main and push; ``serial`` holds it for the whole cycle (safety-boundary
    changes). ``queue`` appends the commit set to the landing queue
    (tools/landing_queue.py) instead and returns at once.
    """
    root = Path(worktree).expanduser().resolve()
    if deadline is not None and (not math.isfinite(deadline) or deadline <= time.time()):
        print("refusing: landing deadline is invalid or expired")
        return 2
    if not (root / ".git").exists():
        print(f"refusing: {root} is not a git worktree")
        return 2
    _git(root, "fetch", "origin", "--quiet")
    unpushed = _git_out(root, "log", "--format=%H",
                        "origin/main..HEAD").split()
    if not unpushed:
        print("nothing to land: HEAD has no commits ahead of origin/main")
        return 2
    if expect is not None and len(unpushed) != expect:
        print(f"refusing: {len(unpushed)} unpushed commit(s), "
              f"--expect said {expect}")
        return 2

    shas = _git_out(root, "log", "--format=%H", "origin/main..HEAD").split()
    shas.reverse()  # oldest first
    if commits is not None and shas != commits:
        print("refusing: current commit set differs from the admitted exact SHA order")
        return 2
    if queue:
        from tools import landing_queue
        if skip_prelanding:
            print("refusing: --skip-prelanding applies only with --foreground; "
                  "queued landings already omit the optional pre-landing pass")
            return 2
        try:
            request = landing_queue.submit(
                landing_queue.default_root(), worktree=root, shas=shas,
                head=_git_out(root, "rev-parse", "HEAD").strip(), expect=expect,
                serial=serial, delivers=delivers, deadline=deadline, max_attempts=max_attempts)
        except (ValueError, OSError, subprocess.CalledProcessError) as error:
            print(f"refusing durable admission: {error}")
            return 2
        worker_state = "waiting" if landing_queue.supervisor_available(landing_queue.default_root()) else "waiting_for_worker"
        print(f"queued {request['id']}: {len(shas)} commit(s) from {root}; {worker_state}; "
              f"retained for this host's worker; deadline {request['deadline']:.0f}; "
              f"status: tools/operator.py landing-status {request['id']}")
        return 0
    base_tip = _git_out(root, "rev-parse", "origin/main").strip()
    if skip_prelanding:
        print("PRE-LANDING CHECK SKIPPED (--skip-prelanding): local proofs "
              "will first run inside the full landing gate")
    elif strict_prelanding:
        code = run_prelanding(root, _git_out(root, "merge-base",
                                             "origin/main", "HEAD"))
        if code != 0:
            print(f"refusing: pre-landing check failed (exit {code}); nothing "
                  "composed or pushed. Fix it, or land without --strict-prelanding")
            return code
    print(f"landing {len(shas)} commit(s) via landclean"
          + (" --serial (lock held for the whole cycle):" if serial else ":"))
    for sha in shas:
        print(f"  {sha}")
    code = (run_landclean(root, shas, serial, deadline=deadline) if deadline is not None
            else run_landclean(root, shas, serial))
    if code != 0 or delivers is None:
        # A failed landing never retires the declared origin idea.
        return code
    # landclean composes in a pristine clone of current origin/main, so the
    # pushed commits can carry DIFFERENT identities than the worktree SHAs.
    # Cite only what a post-push observation of origin/main actually shows;
    # an empty observation means there is no evidence to cite, and an
    # evidence-free retirement is never recorded.
    landed = _observe_landed_commits(root, base_tip, shas)
    if not landed:
        print(f"landing succeeded but the post-push observation of "
              f"origin/main produced no citable commits; NOT retiring "
              f"idea {delivers}")
        print("verify the landing, then retire manually: "
              "python3 tools/mcpcall.py retire_idea "
              + json.dumps({"idea_id": delivers,
                            "reason": "landed via operator land --delivers "
                                      "(cite the observed commits here)",
                            "actor": "operator"}))
        return 1
    return _retire_delivered_idea(delivers, landed)


def _observe_landed_commits(
        root: Path, base_tip: str, pushed: list[str]) -> list[str]:
    """THIS landing's commits as observed on origin/main, oldest first.

    Composition preserves each commit's message, so the observation
    filters what origin/main gained down to commits whose subjects match
    the set we pushed — a concurrent automerge in
    the gate window must never be cited as this idea's landing evidence.
    Empty means the observation failed or found none of our subjects;
    callers must then refuse rather than cite any commit identity.
    """
    try:
        fetched = _git(root, "fetch", "origin", "--quiet", check=False)
        if fetched.returncode != 0:
            return []
        ours = {_git_out(root, "log", "--format=%s", "-1", sha)
                for sha in pushed}
        rows = _git_out(
            root, "log", "--format=%H%x00%s",
            f"{base_tip}..origin/main").splitlines()
    except (OSError, subprocess.CalledProcessError):
        return []
    landed = [row.split("\0", 1)[0] for row in rows
              if "\0" in row and row.split("\0", 1)[1] in ours]
    landed.reverse()  # oldest first
    return landed


def _retire_delivered_idea(idea_id: str, shas: list[str]) -> int:
    """Retire the declared origin idea after a successful landing."""
    reason = ("landed via operator land --delivers; commits observed "
              "on origin/main after the push: " + ", ".join(shas))
    completed = run_retire_idea(
        {"idea_id": idea_id, "reason": reason, "actor": "operator"})
    out = (completed.stdout or "").strip()
    err = (completed.stderr or "").strip()
    combined = f"{out}\n{err}".lower()
    if completed.returncode == 0 and out:
        print(f"retired idea {idea_id} citing "
              f"{len(shas)} observed landed commit(s)")
        return 0
    if "idea.already_retired" in combined:
        print(f"idea {idea_id} was already retired; treating as success")
        return 0
    detail = (err or out or "no output")[-300:]
    print(f"landing succeeded but retiring idea {idea_id} FAILED: {detail}")
    prefix = ""
    if "AGENTOS_BASE_URL" not in os.environ:
        from agentos.paths import state_root

        try:
            marker = json.loads((state_root() / "writer-handover.json").read_text())
            target = marker.get("to") if isinstance(marker, dict) else None
            if isinstance(target, str) and target.startswith("https://") and len(target) <= 300:
                prefix = f"AGENTOS_BASE_URL={shlex.quote(target)} "
                print(f"writer handover target: {target}")
        except (OSError, ValueError):
            pass
    print("retry with: " + prefix + "python3 tools/mcpcall.py retire_idea "
          + json.dumps({"idea_id": idea_id, "reason": reason,
                        "actor": "operator"}))
    return 1


# -- audit ---------------------------------------------------------------

def _looks_like_path(query: str) -> bool:
    return "/" in query or PurePosixPath(query).suffix in PATH_SUFFIXES


def audit(queries: list[str], repo: str | None = None) -> int:
    """Answer existence/content questions from origin/main only."""
    root = Path(repo or SHARED_CHECKOUT).expanduser().resolve()
    fetched = _git(root, "fetch", "origin", "--quiet", check=False)
    if fetched.returncode != 0:
        print("WARN: git fetch origin failed; origin/main may be stale: "
              + (fetched.stderr or "").strip()[:200])
    authority = _git_out(root, "rev-parse", "origin/main")
    print(f"AUTHORITY: origin/main @ {authority}")
    head = _git_out(root, "rev-parse", "HEAD")
    if head != authority and _git(
            root, "merge-base", "--is-ancestor", "HEAD", "origin/main",
            check=False).returncode == 0:
        print(f"WARNING: checked-out HEAD {head} is behind origin/main "
              f"{authority} — working-tree reads here are stale")
    for query in queries:
        if _looks_like_path(query):
            exists = _git(root, "cat-file", "-e",
                          f"origin/main:{query}", check=False)
            if exists.returncode == 0:
                size = _git_out(root, "cat-file", "-s",
                                f"origin/main:{query}")
                print(f"{query}: EXISTS on origin/main ({size} bytes)")
            else:
                print(f"{query}: MISSING on origin/main")
        else:
            grep = _git(root, "grep", "-n", query, "origin/main", "--",
                        "*.py", check=False)
            hits = [line for line in grep.stdout.splitlines() if line][:5]
            if hits:
                print(f"{query}: first {len(hits)} hit(s) on origin/main:")
                for hit in hits:
                    print(f"  {hit}")
            else:
                print(f"{query}: no hits on origin/main in *.py")
    return 0


# -- answer --------------------------------------------------------------

def answer(decision_id: str, choice: str, retries: int = 4) -> int:
    """answer_decision with retries; already_answered is success."""
    arguments = {"decision_id": decision_id, "choice": choice}
    for attempt in range(1, retries + 1):
        completed = run_mcpcall(arguments)
        out = (completed.stdout or "").strip()
        err = (completed.stderr or "").strip()
        combined = f"{out}\n{err}".lower()
        if completed.returncode == 0 and out:
            print(f"attempt {attempt}: answered {decision_id} "
                  f"with {choice!r}")
            return 0
        if "decision.already_answered" in combined:
            print(f"attempt {attempt}: decision.already_answered — "
                  "someone or something answered it; treating as success")
            return 0
        detail = (err or out or "no output")[-200:]
        retryable = not combined.strip() or any(
            marker in combined for marker in RETRYABLE_MARKERS)
        if not retryable:
            print(f"attempt {attempt}: non-retryable failure: {detail}")
            return 1
        print(f"attempt {attempt}: retryable failure: {detail}")
        if attempt < retries:
            print(f"sleeping {RETRY_DELAY_SECONDS}s before retry "
                  "(deploy restarts race answers routinely)")
            time.sleep(RETRY_DELAY_SECONDS)
    print(f"giving up after {retries} attempt(s)")
    return 1


# -- inspect -------------------------------------------------------------

def _read_attestation() -> dict:
    """The deploy driver's attestation, or {} when unreadable."""
    try:
        state = json.loads(
            (STATE_DIR / "continuous-deploy.json").read_text())
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def inspect(repo: str | None = None) -> int:
    """One bounded read-only diagnosis bundle.

    Exit 0 when every observation succeeded — observed problems are
    printed as FLAG lines, they are findings, not observation failures.
    Exit 1 when any observation itself was unavailable.
    """
    ok = True
    root = Path(repo or SHARED_CHECKOUT).expanduser().resolve()

    authority = ""
    fetched = _git(root, "fetch", "origin", "--quiet", check=False)
    if fetched.returncode != 0:
        ok = False
        print("AUTHORITY: unavailable (git fetch origin failed)")
    else:
        authority = _git_out(root, "rev-parse", "origin/main")
        print(f"AUTHORITY: origin/main @ {authority}")

    import urllib.error
    ready, ready_error = None, None
    try:
        try:
            ready = fetch_api("/api/v1/readiness", auth=False)
        except urllib.error.HTTPError as exc:
            # A readiness endpoint answers non-200 while not ready; the
            # body is still the readiness payload.
            ready = json.loads(exc.read())
    except Exception as exc:
        ready_error = exc
    served = str(((ready or {}).get("build") or {}).get("commit") or "")
    # The serving process's own build is the deployed truth; the local deploy
    # driver's attestation is only a fallback (and its parked-red record).
    attestation = _read_attestation()
    deployed_sha = served or str(attestation.get("deployed_commit") or "")
    if deployed_sha:
        print(f"DEPLOYED: {deployed_sha}")
    else:
        ok = False
        print("DEPLOYED: unavailable (no served build and no attestation)")
    failure = attestation.get("failed_candidate")
    if isinstance(failure, dict):
        print("FLAG: deploy gate parked red on "
              f"{failure.get('commit', 'unknown')}: "
              + str(failure.get('detail', ''))[:200])

    if authority and deployed_sha:
        counted = _git(root, "rev-list", "--count",
                       f"{deployed_sha}..{authority}", check=False)
        if counted.returncode == 0:
            lag = int(counted.stdout.strip() or 0)
            print(f"LAG: {lag} commit(s) undeployed")
            if lag:
                print(f"FLAG: deployed build is {lag} commit(s) "
                      "behind origin/main")
        else:
            print("LAG: unknown (deployed commit not in local history)")

    if ready is not None:
        status = str(ready.get("status") or "")
        print(f"READINESS: {status or 'unknown'} "
              f"(build {served or 'unknown'})")
        if status != "ready":
            print(f"FLAG: readiness is {status!r}, not 'ready'")
    else:
        ok = False
        print(f"READINESS: unavailable ({type(ready_error).__name__})")

    try:
        decisions = fetch_api("/api/agent/v1/decisions")
        print(f"OPEN DECISIONS: {len(decisions)}")
    except Exception as exc:
        ok = False
        print(f"OPEN DECISIONS: unavailable ({type(exc).__name__})")

    try:
        page = fetch_api("/api/agent/v1/missions?limit=100", timeout=30.0)
        active = [row for row in page.get("missions", [])
                  if row.get("state") not in TERMINAL_MISSION_STATES]
        print(f"ACTIVE MISSIONS: {len(active)}")
        for row in active[:10]:
            print(f"  {row.get('mission_id')} {row.get('state')} "
                  + str(row.get("goal") or "")[:70])
    except Exception as exc:
        ok = False
        print(f"ACTIVE MISSIONS: unavailable ({type(exc).__name__})")

    porcelain = _git(root, "status", "--porcelain", check=False)
    if porcelain.returncode != 0:
        ok = False
        print("CHECKOUT: unavailable (git status failed)")
    else:
        dirty = [line for line in porcelain.stdout.splitlines()
                 if line.strip()]
        print(f"CHECKOUT: {len(dirty)} dirty path(s) at {root}")
        if dirty:
            print("FLAG: the checkout is dirty — preserve unrelated "
                  "work; land from a clean worktree")
    return 0 if ok else 1


# -- preflight -----------------------------------------------------------

def _guarded_match(path: str, pattern: str) -> bool:
    """Advisory mirror of MissionService._fast_path_for's matching
    (agentos/service.py): fnmatch on the pattern itself, or anywhere
    below a directory pattern's prefix. The service stays enforcement."""
    import fnmatch
    if fnmatch.fnmatch(path, pattern):
        return True
    prefix = pattern[:-1] if pattern.endswith("*") else pattern
    return prefix.endswith("/") and path.startswith(prefix)


def preflight(paths: list[str]) -> int:
    """Classify an intended repair surface BEFORE any edit is made."""
    try:
        registry = fetch_api("/api/agent/v1/policy")
        entry = registry.get("workflow.guarded_paths") or {}
        patterns = [str(item) for item in (entry.get("value") or [])]
    except Exception as exc:
        print(f"POLICY: unavailable ({type(exc).__name__}) — "
              "cannot preflight; observe the serve first "
              "(tools/operator.py inspect)")
        return 1

    findings: list[str] = []
    verdict = "DIRECT_REPAIR_ALLOWED"

    hits = [(path, pattern) for path in paths for pattern in patterns
            if _guarded_match(path, pattern)]
    from agentos.policy import governance_review_required
    hits.extend((path, 'mandatory governance boundary') for path in paths
                if governance_review_required([path]))
    if hits:
        verdict = "PROTECTED_BOUNDARY"
        for path, pattern in hits:
            findings.append(
                f"rule: {'governance floor' if pattern == 'mandatory governance boundary' else 'workflow.guarded_paths'} matches {path} "
                f"(pattern {pattern})")
        findings.append(
            "enforcement: guarded lane — full verification and "
            "independent review in-pipeline; the deploy gate stays "
            "unconditional")
        findings.append(
            "smallest step: follow the invariants ceremony (inspect the "
            "governing invariant, add negative-path coverage) before "
            "editing")

    failure = _read_attestation().get("failed_candidate")
    if isinstance(failure, dict):
        findings.append(
            f"local diagnostic: {STATE_DIR / 'continuous-deploy.json'} "
            f"records failed candidate {failure.get('commit', 'unknown')}; "
            f"not bound to selected target {SERVE_BASE}; "
            "does not establish that target's release status")

    print(verdict)
    for line in findings:
        print(f"  {line}")
    return {"DIRECT_REPAIR_ALLOWED": 0,
            "PROTECTED_BOUNDARY": 2}[verdict]


# -- CLI -----------------------------------------------------------------

def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="tools/operator.py",
        description="Operator process rails: prove, land, audit, answer.")
    sub = parser.add_subparsers(dest="command", required=True)

    prove_parser = sub.add_parser(
        "prove", help="run tests with restricted environment and disposable state; preserve exit code")
    prove_parser.add_argument("worktree")
    prove_parser.add_argument("modules", nargs="+")

    land_parser = sub.add_parser(
        "land", help="landclean the worktree's unpushed commits")
    land_parser.add_argument("worktree")
    land_parser.add_argument("--expect", type=int, default=None)
    land_parser.add_argument(
        "--delivers", default=None, metavar="IDEA_ID",
        help="retire this origin idea through MCP after landclean succeeds")
    land_parser.add_argument(
        "--skip-prelanding", action="store_true",
        help="foreground compatibility option; the optional pre-landing pass "
             "is already omitted by default")
    land_parser.add_argument(
        "--serial", action="store_true",
        help="hold the landing lock for the whole compose/gate/push cycle "
             "(safety-boundary changes)")
    land_parser.add_argument(
        "--queue", action="store_true",
        help="durably submit the exact commit set (the default)")
    land_parser.add_argument("--foreground", action="store_true",
                             help="perform one synchronous landing attempt")
    land_parser.add_argument("--strict-prelanding", action="store_true",
                             help="foreground only: run local proofs before landing "
                                  "and refuse to compose on failure")
    land_parser.add_argument("--commit", action="append", dest="commits",
                             help="require this exact SHA, in order (worker binding)")
    land_parser.add_argument("--deadline", type=float, default=None,
                             help="last permissible push time, Unix seconds (default 24h)")
    land_parser.add_argument("--max-attempts", type=int, default=100)

    drain_parser = sub.add_parser(
        "drain", help="land queued requests in order, one drainer")
    drain_parser.add_argument("--once", action="store_true",
                              help="return when the queue is empty")
    drain_parser.add_argument("--wait", type=float, default=30.0,
                              help="seconds between those attempts")
    cancel_parser = sub.add_parser("cancel-landing", help="cancel a pending host-local landing")
    cancel_parser.add_argument("request_id")
    status_parser = sub.add_parser("landing-status", help="read host-local landing progress as JSON")
    status_parser.add_argument("request_id", nargs="?", default=None)

    audit_parser = sub.add_parser(
        "audit", help="answer existence questions from origin/main only")
    audit_parser.add_argument("queries", nargs="+",
                              metavar="path-or-symbol")
    audit_parser.add_argument("--repo", default=None)

    answer_parser = sub.add_parser(
        "answer", help="answer_decision with restart-racing retries")
    answer_parser.add_argument("decision_id")
    answer_parser.add_argument("choice")
    answer_parser.add_argument("--retries", type=int, default=4)

    inspect_parser = sub.add_parser(
        "inspect", help="one bounded read-only production diagnosis")
    inspect_parser.add_argument("--repo", default=None)

    preflight_parser = sub.add_parser(
        "preflight",
        help="classify an intended repair surface before editing")
    preflight_parser.add_argument("paths", nargs="+", metavar="path")

    sql_parser = sub.add_parser("core-sql", help="read-only query on the core database")
    sql_parser.add_argument("sql")
    dump_parser = sub.add_parser("stack-dump", help="every thread's stack of a core process")
    dump_parser.add_argument("process", choices=("worker", "brain", "serve"))
    login_parser = sub.add_parser("codex-login", help="held Codex device login on a Fly worker")
    login_parser.add_argument("host")
    login_parser.add_argument("--app", required=True)
    login_parser.add_argument("--machine", required=True)

    args = parser.parse_args(argv)
    if args.command == "prove":
        return prove(args.worktree, args.modules)
    if args.command == "land":
        if args.queue and args.foreground:
            parser.error("--queue and --foreground are mutually exclusive")
        return land(args.worktree, expect=args.expect, delivers=args.delivers,
                    skip_prelanding=args.skip_prelanding, serial=args.serial,
                    queue=not args.foreground, commits=args.commits,
                    deadline=args.deadline, max_attempts=args.max_attempts,
                    strict_prelanding=args.strict_prelanding)
    if args.command == "drain":
        from tools import landing_queue
        return landing_queue.drain(landing_queue.default_root(), once=args.once,
                                   wait=args.wait)
    if args.command == "cancel-landing":
        from tools import landing_queue
        cancelled = landing_queue.cancel(landing_queue.default_root(), args.request_id)
        print("cancelled" if cancelled else "not pending; active effects cannot be interrupted")
        return 0 if cancelled else 2
    if args.command == "landing-status":
        from tools import landing_queue
        rows = landing_queue.status(landing_queue.default_root(), args.request_id)
        print(json.dumps(rows[0] if args.request_id and rows else rows, sort_keys=True))
        return 2 if args.request_id and not rows else 0
    if args.command == "audit":
        return audit(args.queries, repo=args.repo)
    if args.command == "answer":
        return answer(args.decision_id, args.choice, retries=args.retries)
    if args.command == "inspect":
        return inspect(repo=args.repo)
    if args.command == "preflight":
        return preflight(args.paths)
    if args.command in ("core-sql", "stack-dump", "codex-login"):
        from tools import operator_core
        if args.command == "core-sql":
            return operator_core.core_sql(args.sql)
        if args.command == "stack-dump":
            return operator_core.stack_dump(args.process)
        return operator_core.codex_login(args.host, app=args.app, machine=args.machine)
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
