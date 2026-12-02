"""Install readiness and a disposable first verified result (roadmap E22).

``agentos setup check`` tells a new operator, in plain words, what this host
already has and what is missing for Agent OS, with the exact next step for
each gap. ``agentos setup demo`` produces one verified result in a throwaway
repository with no credentials, no model and no network: the checks fail on
the base commit, a candidate change makes them pass, and the evidence (both
commits, the diff digest, both check results) is written to a file.
``agentos setup resume`` walks provider onboarding (GitHub plus one coding
engine), rechecks every step it remembers, and names the next login or
install command; the person runs that command. The install, update, rollback
and uninstall guide is docs/INSTALL.md.

Check and demo never read or write the Agent OS state root; the demo works
in its own temporary directory and removes it unless asked to keep it.
Resume keeps one small progress file there that holds step identifiers and
confirmation times only, never credentials or probe output.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform as platform_module
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time

from . import engine_health, paths
from .payment_routes import engine_route

#: Read from pyproject.toml when it is beside the package, else this floor.
DEFAULT_MIN_PYTHON = (3, 12)
POSTGRES_MAJOR = 18
SERVE_PORT = 4747
MIN_FREE_BYTES = 5 * 1024 ** 3
#: Where Homebrew keeps PostgreSQL 18 when it is not on PATH.
POSTGRES_BIN_DIRS = ("/opt/homebrew/opt/postgresql@18/bin", "/usr/local/opt/postgresql@18/bin",
                     "/usr/lib/postgresql/18/bin")
ENGINE_CLIS = ("claude", "codex")
ENGINE_LOGIN_ROWS = tuple(f"Coding engine login ({name})" for name in ENGINE_CLIS)
DEMO = "demo"
#: Plain words for each engine route kind, printed under the engine's row.
ROUTE_WORDS = {"provider_allowance": "Billing: runs on your own subscription login; "
                                     "Agent OS uses no API key."}
BUILDS = "builds"
SUPPORTED = (
    "Supported hosts: macOS on Apple silicon (local core), and Linux through the "
    "core container image (containers/core/Dockerfile). Windows is not supported.")


def _check(name, ok, detail, remedy, needed_for, *, warn=False):
    status = "ready" if ok else "warning" if warn else "missing"
    return {"name": name, "status": status, "detail": detail,
            "remedy": None if ok else remedy, "needed_for": needed_for}


def min_python(root=None):
    pyproject = Path(root or Path(__file__).resolve().parents[1]) / "pyproject.toml"
    try:
        match = re.search(r'requires-python\s*=\s*">=\s*(\d+)\.(\d+)', pyproject.read_text())
    except OSError:
        match = None
    return (int(match.group(1)), int(match.group(2))) if match else DEFAULT_MIN_PYTHON


def _run(run, argv, timeout=10):
    try:
        return run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None


def _postgres_version(run, binary):
    result = _run(run, [binary, "--version"])
    found = re.search(r"\(PostgreSQL\) (\d+)", result.stdout) if result and result.returncode == 0 else None
    return int(found.group(1)) if found else None


def _postgres(which, run, exists=os.path.exists):
    """PostgreSQL 18 on PATH or where Homebrew and Debian keep it; PATH may hold an older one."""
    candidates = [which("postgres"), *(str(Path(d) / "postgres") for d in POSTGRES_BIN_DIRS)]
    seen = {}
    for binary in dict.fromkeys(c for c in candidates if c and exists(c)):
        seen[binary] = _postgres_version(run, binary)
        if seen[binary] == POSTGRES_MAJOR:
            break
    match = next((b for b, v in seen.items() if v == POSTGRES_MAJOR), None)
    ok = match is not None
    detail = (f"PostgreSQL {POSTGRES_MAJOR} at {match}" if ok else
              "; ".join(f"PostgreSQL {v} at {b}" for b, v in seen.items() if v) or "no postgres binary found")
    return _check("PostgreSQL 18", ok, detail,
                  "Install PostgreSQL 18 (macOS: brew install postgresql@18; Linux: the PGDG "
                  "postgresql-18 package). The core image already includes it.", BUILDS)


def _github_check(which, run):
    gh = which("gh")
    auth = _run(run, [gh, "auth", "status"]) if gh else None
    return _check("GitHub CLI login", bool(auth) and auth.returncode == 0,
                  "logged in" if auth is not None and auth.returncode == 0 else
                  ("gh found, not logged in" if gh else "gh not found"),
                  "Install the GitHub CLI and run: gh auth login. Agent OS opens draft pull "
                  "requests through it; no token is stored in Agent OS.", BUILDS)


def _engine_login(engine, name, run):
    def run_probe(argv, **kwargs):
        return run(argv, timeout=engine_health.PROBE_TIMEOUT_SECONDS, **kwargs)

    observation = engine_health.probe_engine(engine, run=run_probe)
    ready = observation["ready"]
    detail = "logged in" if ready else f"login not confirmed ({observation['status']})"
    row = _check(name, ready, detail, f"Run: {engine} login.", BUILDS)
    row["route"] = engine_route(engine)["kind"]
    return row


def _engine_checks(which, run):
    rows = [_engine_login(engine, name, run)
            for engine, name in zip(ENGINE_CLIS, ENGINE_LOGIN_ROWS) if which(engine)]
    return rows or [_check(
        "Coding engine CLI", False, "none found",
        "Install and log in to Claude Code (claude login) or Codex (codex login). Agent OS runs "
        "your own subscription login; it never asks for an API key.", BUILDS)]


def checks(*, which=shutil.which, run=subprocess.run, system=None, state_dir=None,
           disk_usage=shutil.disk_usage, port_free=None, python=None, exists=os.path.exists,
           find_spec=importlib.util.find_spec):
    """Every readiness check, in the order an operator fixes them."""
    system = system or platform_module.system()
    python = python or sys.version_info[:2]
    floor = min_python()
    rows = [_check("Python", tuple(python) >= floor, f"Python {python[0]}.{python[1]}",
                   f"Install Python {floor[0]}.{floor[1]} or newer.", DEMO)]
    rows.append(_check("Git", bool(which("git")), which("git") or "git not found",
                       "Install Git (macOS: xcode-select --install).", DEMO))
    rows.append(_github_check(which, run))
    rows.append(_postgres(which, run, exists))
    driver = find_spec("psycopg") is not None
    rows.append(_check("PostgreSQL driver", driver,
                       "psycopg installed" if driver else "psycopg not found",
                       "Install the PostgreSQL Python driver: pip install -e '.[postgres]'.", BUILDS))
    rows.extend(_engine_checks(which, run))
    if system == "Darwin":
        contained, detail = Path("/usr/bin/sandbox-exec").exists(), "macOS Seatbelt"
    elif system == "Linux":
        contained, detail = bool(which("bwrap")), "bubblewrap"
    else:
        contained, detail = False, f"{system} has no supported write containment"
    rows.append(_check("Write containment", contained, detail,
                       "Agent OS refuses to run an engine without write containment. On Linux "
                       "install bubblewrap; other systems are not supported.", BUILDS))
    rows.append(_state_dir_check(Path(state_dir or paths.state_root()), disk_usage))
    free = (port_free or _port_free)(SERVE_PORT)
    rows.append(_check(f"Port {SERVE_PORT}", free, "free" if free else "in use",
                       f"Something already listens on {SERVE_PORT}. If it is agentos serve, this is "
                       "fine; otherwise stop it or pass --port to agentos serve.", BUILDS, warn=True))
    return rows


def _state_dir_check(root, disk_usage):
    existing = next((p for p in (root, *root.parents) if p.exists()), Path("/"))
    try:
        free = disk_usage(existing).free
    except OSError:
        free = 0
    writable = os.access(existing, os.W_OK)
    ok = writable and free >= MIN_FREE_BYTES
    return _check("State directory", ok, f"{root} ({free // 1024 ** 3} GiB free)",
                  f"Agent OS keeps its state in {root}. It needs a writable location with at "
                  f"least {MIN_FREE_BYTES // 1024 ** 3} GiB free; set AGENTOS_STATE_ROOT to move it.",
                  BUILDS)


def _port_free(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def summary(rows):
    missing = [row for row in rows if row["status"] == "missing"]
    demo_ready = not any(row["needed_for"] == DEMO for row in missing)
    engine_ready = any(row["name"] in ENGINE_LOGIN_ROWS and row["status"] == "ready"
                       for row in rows)
    driver_ready = any(row["name"] == "PostgreSQL driver" and row["status"] == "ready"
                       for row in rows)
    builds_ready = engine_ready and driver_ready and not any(
        row["name"] not in ENGINE_LOGIN_ROWS for row in missing)
    return {"ready_for_demo": demo_ready, "ready_for_builds": builds_ready,
            "missing": [row["name"] for row in missing]}


def render(rows, out):
    for row in rows:
        mark = {"ready": "ready  ", "warning": "check  ", "missing": "MISSING"}[row["status"]]
        print(f"{mark}  {row['name']}: {row['detail']}", file=out)
        if row.get("route"):
            print(f"         {ROUTE_WORDS.get(row['route'], 'Billing route: ' + row['route'])}",
                  file=out)
        if row["remedy"]:
            print(f"         Do this: {row['remedy']}", file=out)
    state = summary(rows)
    print("", file=out)
    if state["ready_for_builds"]:
        print("Ready. Next: agentos setup demo, then agentos serve.", file=out)
    elif state["ready_for_demo"]:
        print(f"Ready for the demo (agentos setup demo). Before real Builds, fix: "
              f"{', '.join(state['missing'])}.", file=out)
    else:
        print(f"Not ready. Fix first: {', '.join(state['missing'])}.", file=out)
    print(SUPPORTED, file=out)


PROGRESS_SCHEMA = "agentos.setup-progress.v1"
PROGRESS_FILE = "setup-progress.json"
GITHUB_STEP = "github"
#: Provider onboarding steps in the order resume walks them.
PROVIDER_STEPS = (GITHUB_STEP, *ENGINE_CLIS)
STEP_NAMES = {GITHUB_STEP: "GitHub CLI login", **dict(zip(ENGINE_CLIS, ENGINE_LOGIN_ROWS))}
INSTALL_GITHUB = ("Install the GitHub CLI (https://cli.github.com; macOS: brew install gh), "
                  "then run: gh auth login")
INSTALL_ENGINE = ("Install Claude Code (npm install -g @anthropic-ai/claude-code) or Codex "
                  "(npm install -g @openai/codex), then run: claude login or codex login")


class ProgressError(Exception):
    """The progress file cannot be used; the message says how to recover."""


def progress_path(state_dir=None):
    return Path(state_dir or paths.state_root()) / PROGRESS_FILE


def _unusable(path, reason):
    return ProgressError(
        f"Setup progress at {path} is {reason}. It only records which provider steps were "
        "confirmed, so starting over loses nothing: run agentos setup resume --reset "
        "(or delete that file), and every step is checked again.")


def load_progress(path):
    """Confirmed step -> confirmation time; a missing file means nothing is confirmed."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except OSError as error:
        raise _unusable(path, f"unreadable ({error.strerror or type(error).__name__})") from None
    except ValueError:
        raise _unusable(path, "malformed (not valid JSON)") from None
    steps = data.get("steps") if isinstance(data, dict) and set(data) == {"schema", "steps"} \
        and data["schema"] == PROGRESS_SCHEMA else None
    if not isinstance(steps, dict) or not all(
            step in PROVIDER_STEPS and isinstance(fact, dict) and set(fact) == {"confirmed_at"}
            and isinstance(fact["confirmed_at"], str) for step, fact in steps.items()):
        raise _unusable(path, "malformed (not a setup progress file this version understands)")
    return {step: fact["confirmed_at"] for step, fact in steps.items()}


def save_progress(path, confirmed):
    """Replace the progress file atomically: a reader sees the old or the new file, never half."""
    payload = {"schema": PROGRESS_SCHEMA, "steps": {
        step: {"confirmed_at": confirmed[step]} for step in PROVIDER_STEPS if step in confirmed}}
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor, temporary = tempfile.mkstemp(prefix=f".{PROGRESS_FILE}.", dir=path.parent)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except OSError as error:
        if temporary is not None and os.path.exists(temporary):
            os.unlink(temporary)
        raise ProgressError(
            f"Setup progress at {path} could not be saved ({error.strerror or type(error).__name__}). "
            "Make that directory writable, or set AGENTOS_STATE_ROOT to one that is, then run "
            "agentos setup resume again.") from None


def _provider_probe(step, which, run):
    """(installed, confirmed, detail) from the same bounded probes setup check uses."""
    if step == GITHUB_STEP:
        row = _github_check(which, run)
        return bool(which("gh")), row["status"] == "ready", row["detail"]
    if not which(step):
        return False, False, f"{step} not found"
    row = _engine_login(step, STEP_NAMES[step], run)
    return True, row["status"] == "ready", row["detail"]


def _next_step(steps):
    github, engines = steps[0], steps[1:]
    if github["status"] != "done":
        return "Run: gh auth login" if github["installed"] else INSTALL_GITHUB
    if any(step["status"] == "done" for step in engines):
        return None
    installed = [step["step"] for step in engines if step["installed"]]
    return ("Run: " + " or ".join(f"{engine} login" for engine in installed)
            if installed else INSTALL_ENGINE)


def resume(*, which=None, run=None, state_dir=None, reset=False, now=None):
    """Recheck every provider step, saving each confirmation the moment it lands.

    A step confirmed earlier is probed again; if the login expired, the CLI
    is gone, or the probe fails or times out, the step reopens and leaves the
    progress file. Onboarding is GitHub plus at least one engine, which is
    not full Build readiness (agentos setup check covers the rest).
    """
    which, run = which or shutil.which, run or subprocess.run
    now = now or (lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    path = progress_path(state_dir)
    if reset:
        try:
            path.unlink(missing_ok=True)
        except OSError as error:
            raise _unusable(path, f"not removable ({error.strerror or type(error).__name__})") from None
    confirmed = load_progress(path)
    remembered = list(confirmed)
    steps = []
    for step in PROVIDER_STEPS:
        installed, ok, detail = _provider_probe(step, which, run)
        if ok or step in confirmed:
            if ok:
                confirmed[step] = now()
            else:
                del confirmed[step]
            save_progress(path, confirmed)
        steps.append({"step": step, "name": STEP_NAMES[step], "installed": installed,
                      "status": "done" if ok else "reopened" if step in remembered else "open",
                      "detail": detail})
    next_step = _next_step(steps)
    return {"progress": str(path), "remembered": remembered, "steps": steps,
            "provider_onboarding_complete": next_step is None, "next": next_step}


def render_resume(result, out):
    if result["remembered"]:
        names = ", ".join(STEP_NAMES[step] for step in result["remembered"])
        print(f"Remembered from an earlier run: {names}. Rechecking every step now.", file=out)
    for step in result["steps"]:
        mark = {"done": "done    ", "reopened": "REOPENED", "open": "open    "}[step["status"]]
        print(f"{mark}  {step['name']}: {step['detail']}", file=out)
    print("", file=out)
    if result["next"]:
        print(f"Next: {result['next']}", file=out)
        print("You run that command yourself; Agent OS never starts a login or stores "
              "credentials. Then run agentos setup resume again.", file=out)
    else:
        engines = [step["step"] for step in result["steps"][1:] if step["status"] == "done"]
        print(f"Provider onboarding complete: GitHub and {' and '.join(engines)} are confirmed.",
              file=out)
        print("This is not full Build readiness. Run agentos setup check for PostgreSQL, write "
              "containment and the rest.", file=out)
    print(f"Progress: {result['progress']} (confirmed steps only)", file=out)


def _resume_cli(args, out):
    try:
        result = resume(reset=args.reset)
    except ProgressError as error:
        print(json.dumps({"error": str(error)}) if args.json else error, file=out)
        return 2
    except KeyboardInterrupt:
        print("Interrupted. Every step confirmed so far is saved; run agentos setup resume to "
              "continue.", file=out)
        return 130
    if args.json:
        print(json.dumps(result, indent=2), file=out)
    else:
        render_resume(result, out)
    return 0 if result["provider_onboarding_complete"] else 1


GREETING ='def greet(name):\n    return f"Hello, {name}"\n'
CHANGED = 'def greet(name):\n    return f"Hello, {name}!"\n'
TEST = ('import unittest\n\nfrom greeting import greet\n\n\n'
        'class GreetTest(unittest.TestCase):\n'
        '    def test_greeting_ends_with_an_exclamation_mark(self):\n'
        '        self.assertEqual(greet("Ada"), "Hello, Ada!")\n\n\n'
        'if __name__ == "__main__":\n    unittest.main()\n')
CHECK = [sys.executable, "-m", "unittest", "-q"]


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=agentos-demo",
                           "-c", "user.email=demo@agentos.invalid", *args],
                          capture_output=True, text=True, check=True).stdout.strip()


def _verify(worktree):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONDONTWRITEBYTECODE": "1"}
    result = subprocess.run(CHECK, cwd=worktree, capture_output=True, text=True, timeout=60,
                            check=False, env=env)
    output = result.stdout + result.stderr
    return {"command": " ".join(["python3", *CHECK[1:]]), "exit_code": result.returncode,
            "passed": result.returncode == 0,
            "output_sha256": hashlib.sha256(output.encode()).hexdigest(),
            "output_tail": output.strip().splitlines()[-1:] if output.strip() else []}


def demo(*, keep=False, out=None, directory=None):
    """One verified result in a throwaway repository; returns the evidence."""
    out = out or sys.stdout
    started = time.monotonic()
    root = Path(directory or tempfile.mkdtemp(prefix="agentos-demo-"))
    try:
        repo, candidate = root / "repo", root / "candidate"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        (repo / "greeting.py").write_text(GREETING)
        (repo / "test_greeting.py").write_text(TEST)
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "A greeting without its exclamation mark")
        base = _git(repo, "rev-parse", "HEAD")
        _git(repo, "worktree", "add", "-q", "-b", "agentos/demo", str(candidate), base)
        (candidate / "greeting.py").write_text(CHANGED)
        _git(candidate, "commit", "-qam", "End the greeting with an exclamation mark")
        head = _git(candidate, "rev-parse", "HEAD")
        diff = _git(repo, "diff", base, head)
        evidence = {
            "schema": "agentos.setup-demo.v1", "base_commit": base, "candidate_commit": head,
            "changed_files": _git(repo, "diff", "--name-only", base, head).splitlines(),
            "diff_sha256": hashlib.sha256(diff.encode()).hexdigest(),
            "before": _verify(repo), "after": _verify(candidate),
            "seconds": round(time.monotonic() - started, 2),
        }
        evidence["verified"] = not evidence["before"]["passed"] and evidence["after"]["passed"]
        record = root / "evidence.json"
        record.write_text(json.dumps(evidence, indent=2) + "\n")
        _report(evidence, record if keep else None, out)
        return evidence
    finally:
        if not keep:
            shutil.rmtree(root, ignore_errors=True)


def _report(evidence, record, out):
    word = {True: "passed", False: "failed"}
    print("First verified result (disposable demo: no credentials, no model, no network)", file=out)
    print(f"  Change   {', '.join(evidence['changed_files'])} "
          f"({evidence['base_commit'][:10]} -> {evidence['candidate_commit'][:10]})", file=out)
    print(f"  Before   {evidence['before']['command']} {word[evidence['before']['passed']]}: "
          "the check catches the missing change", file=out)
    print(f"  After    {evidence['after']['command']} {word[evidence['after']['passed']]}", file=out)
    print(f"  Result   {'verified' if evidence['verified'] else 'NOT verified'} in "
          f"{evidence['seconds']} s of setup time; a real Build adds model time", file=out)
    if record is not None:
        print(f"  Evidence {record}", file=out)
    print("A real Build adds three things: a coding engine writes the change inside write "
          "containment, a different engine reviews it, and delivery opens a draft pull request. "
          "Run agentos setup check to see what they need.", file=out)


def add_cli(sub):
    setup = sub.add_parser("setup", help="check install readiness, resume provider onboarding, "
                                         "or run the first-result demo")
    actions = setup.add_subparsers(dest="setup_action", required=True)
    check = actions.add_parser("check", help="what this host has and what is missing")
    check.add_argument("--json", action="store_true")
    run_demo = actions.add_parser("demo", help="one verified result in a throwaway repository")
    run_demo.add_argument("--keep", action="store_true", help="keep the demo directory and evidence")
    run_demo.add_argument("--json", action="store_true")
    run_resume = actions.add_parser(
        "resume", help="recheck provider onboarding and name the next unfinished step")
    run_resume.add_argument("--reset", action="store_true",
                            help="forget remembered steps and check every one again")
    run_resume.add_argument("--json", action="store_true")


def cli(args, out=None):
    out = out or sys.stdout
    if args.setup_action == "resume":
        return _resume_cli(args, out)
    if args.setup_action == "check":
        rows = checks()
        if args.json:
            print(json.dumps({"checks": rows, **summary(rows)}, indent=2), file=out)
        else:
            render(rows, out)
        return 0 if summary(rows)["ready_for_demo"] else 1
    evidence = demo(keep=args.keep, out=sys.stderr if args.json else out)
    if args.json:
        print(json.dumps(evidence, indent=2), file=out)
    return 0 if evidence["verified"] else 1
