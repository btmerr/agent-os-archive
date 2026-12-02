"""Planning-time verification dry run.

Before the Oracle plans, Agent OS asks one cheap question of the repository:
does its own canonical verification command pass at the base commit the plan
is written against? A red base means every mission planned on it would fail
verification for reasons that have nothing to do with the idea; the planner
must know that before it writes a spec (the "broken main" cycle,
corpus/notes/2026-09-07-refusal-and-recovery-tests.md).

The run is bounded and contained: the clean planning checkout, the scrubbed
verification environment, the same seatbelt profile contained verification
uses (no network), one timeout. Anything that cannot be run that way is an
``unknown`` verdict with a named reason, never a bare run. Repositories whose
canonical verification is the deploy gate itself are skipped: minutes of
shards are not a planning-time question.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path

SCHEMA = "planning-verification-dry-run.v1"
EVENT_KIND = "oracle.verification_dry_run"
DRY_RUN_TIMEOUT_SECONDS = 120.0
DRY_RUN_TAIL_CHARS = 2000
DRY_RUN_SKIP_SLUGS = frozenset({"btmerr/agent-os-v1"})
_GIT_ENV = {"PATH": "/usr/bin:/bin", "GIT_TERMINAL_PROMPT": "0"}


#: The Fly check-cell app (agentos/runner/fly_verify.py APP_ENV).
_CHECK_APP_ENV = "AGENTOS_FLY_CHECK_APP"


def _unknown(base: dict, reason: str) -> dict:
    return {**base, "verdict": "unknown", "reason": reason[:200]}


def _clean_checkout(root: Path, run) -> bool:
    status = run(
        ["/usr/bin/git", "status", "--porcelain", "--untracked-files=all"],
        cwd=root, env=_GIT_ENV, capture_output=True, text=True, check=False)
    return status.returncode == 0 and not (status.stdout or "").strip()


def verification_dry_run(
    planning_root: str | Path, repository: Mapping, *, run=subprocess.run,
    timeout: float = DRY_RUN_TIMEOUT_SECONDS, containment=None,
    wrapper: str | None = None,
) -> dict:
    """Run the repository's canonical verification at the base, contained.

    Returns a bounded snapshot: verdict ``pass`` / ``fail`` / ``unknown``,
    the argv, exit code, elapsed seconds, an output tail, and for
    ``unknown`` the reason. ``run``, ``containment`` (provider, available),
    and ``wrapper`` are seams for tests; production resolves them from the
    verification runner.
    """
    canonical = repository.get("canonical_verification") or {}
    argv = [str(item) for item in (canonical.get("argv") or [])]
    base = {"schema": SCHEMA, "argv": argv,
            "base_commit": repository.get("base_commit"),
            "verdict": "unknown", "reason": None, "exit_code": None,
            "elapsed_seconds": None, "tail": ""}
    if not argv:
        return _unknown(base, "no_canonical_command")
    if repository.get("slug") in DRY_RUN_SKIP_SLUGS:
        return _unknown(base, "deploy_gate_owns_verification")
    root = Path(planning_root)
    if not root.is_dir() or not _clean_checkout(root, run):
        return _unknown(base, "checkout_dirty")
    from ..runner import verify as verify_mod
    provider, available = (verify_mod._containment_provider()
                           if containment is None else containment)
    if provider == verify_mod.MACHINE_CELL_PROVIDER and available:
        # The Fly core verifies in disposable check cells; a planning-time
        # cell is not worth its minutes. Skipped is not unavailable: every
        # repository but agent-os-v1 was refused at approval on the core
        # for a "broken runtime" that verification never used (2026-10-28).
        return _unknown(base, "dry_run_skipped_on_machine_cell")
    if not available and os.environ.get(_CHECK_APP_ENV, "").strip():
        # The hosted core itself has no local boundary: its verification runs
        # in Fly check cells (AGENTOS_FLY_CHECK_APP). The machine-cell skip
        # above never matched there, so every Build was still refused at
        # approval for "containment unavailable" (e2e check, 2026-10-29).
        return _unknown(base, "dry_run_skipped_on_check_cell")
    if provider != "seatbelt" or not available:
        return _unknown(base, "containment_unavailable")
    with tempfile.TemporaryDirectory(prefix="planning-dry-run-") as name:
        scratch = Path(name)
        env = verify_mod.scrub_and_passthrough_env(scratch, worktree=root)
        executable = shutil.which(argv[0], path=env.get("PATH"))
        if executable is None:
            return _unknown(base, "executable_not_found")
        try:
            wrapper = wrapper or verify_mod._configured_wrapper("seatbelt")
            _, dependencies = verify_mod._command_dependencies(executable, root)
            developer_files, developer_roots, developer_literals = verify_mod._nested_developer_tool_resources()
            dependencies = (*dependencies, *developer_files, *verify_mod._host_python_runtime_dependency())
            libraries, runtime_roots, runtime_literals = verify_mod._loadable_runtime_resources(dependencies)
            uv_environment, uv_roots = verify_mod._uv_dependency_context(root, scratch, network=False, seed_cache=True)
            env.update(uv_environment)
            profile, _ = verify_mod._containment_profile(
                worktree=root, scratch=scratch, network=False,
                dependency_roots=(*dependencies, *libraries, *uv_roots),
                runtime_read_roots=(*runtime_roots, *developer_roots),
                runtime_read_literals=(*runtime_literals, *developer_literals))
        except Exception as exc:  # no wrapper on this host, profile refused
            return _unknown(base, f"containment_unavailable: {exc}")
        profile_path = scratch / "planning-dry-run.sb"
        profile_path.write_text(profile, encoding="utf-8")
        launch = [wrapper, "-f", profile_path.as_posix(), executable,
                  *argv[1:]]
        started = time.monotonic()
        try:
            completed = run(launch, cwd=root, env=env, capture_output=True,
                            text=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return {**_unknown(base, "timeout"),
                    "elapsed_seconds": float(timeout)}
        except (OSError, ValueError) as exc:
            return _unknown(base, f"launch: {exc}")
        elapsed = round(time.monotonic() - started, 1)
    # Dependency setup on stderr must not hide test failures on stdout.
    half_tail = DRY_RUN_TAIL_CHARS // 2
    tail = ((completed.stdout or "")[-half_tail:]
            + (completed.stderr or "")[-half_tail:])
    result = {**base, "verdict": "pass" if completed.returncode == 0 else "fail",
            "exit_code": completed.returncode, "elapsed_seconds": elapsed,
            "tail": tail[-DRY_RUN_TAIL_CHARS:], "reason": None}
    if infrastructure_failure(result):
        result.update(verdict="unknown", reason="verification_runtime_unavailable")
    return result


def infrastructure_failure(snapshot: Mapping) -> bool:
    """Recognize unavailable verification, including older recorded failures."""
    reason = str(snapshot.get("reason") or "")
    if reason.startswith(("containment_unavailable", "launch:",
                          "executable_not_found", "verification_runtime_unavailable")):
        return True
    tail = str(snapshot.get("tail") or "")
    return snapshot.get("exit_code") not in (None, 0) and any(marker in tail for marker in (
        "file system sandbox blocked open()", "unable to load libxcrun",
    ))


def dry_run_context(snapshot: Mapping) -> str:
    """The prompt block: what the base does with its own verification."""
    argv = " ".join(snapshot.get("argv") or []) or "(none)"
    verdict = str(snapshot.get("verdict") or "unknown")
    head = ("Verification dry-run (Agent OS ran the repository's canonical "
            "verification command at the base commit, in a clean contained "
            "checkout): ")
    if verdict == "pass":
        return (head + f"PASS in {snapshot.get('elapsed_seconds')}s: {argv}. "
                "The base is green; keep verification_commands to this "
                "command unless the idea needs more.")
    if verdict == "fail":
        return (head + f"FAIL (exit {snapshot.get('exit_code')}) in "
                f"{snapshot.get('elapsed_seconds')}s: {argv}.\nOutput tail:\n"
                f"{snapshot.get('tail') or ''}\n"
                "The repository's own verification already fails at the base. "
                "A Mission planned here must make it pass (name the failing "
                "test in the outcome and success criteria) or say exactly why "
                "that failure is outside its scope. Never propose verification "
                "that cannot pass on the base you plan against.")
    return (head + f"UNKNOWN ({snapshot.get('reason') or 'not run'}): {argv}. "
            "This is not a passing base check. Preserve focused checks for the task "
            "and include the canonical command when present. Resolve unavailable "
            "verification before execution.")


def event_payload(snapshot: Mapping, *, engine: str, repo_root: str) -> dict:
    """The durable record: verdict and shape, never the output tail."""
    return {"kind": EVENT_KIND, "engine": engine, "repo_root": repo_root,
            **{key: snapshot.get(key) for key in (
                "schema", "argv", "base_commit", "verdict", "reason",
                "exit_code", "elapsed_seconds")}}
