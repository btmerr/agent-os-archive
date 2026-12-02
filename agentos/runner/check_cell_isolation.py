"""Opt-in Fly check-cell command boundaries; never used by local verification.

The outer collector owns control records. Bubblewrap builds a fresh filesystem
and PID/IPC/network namespaces for the inner trusted verifier. Only this
command's output directory is writable on the host; runtime mounts are read
only and other commands' paths do not exist. Losing the namespace's init kills
all its descendants, including double forks. No weaker launch is available.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

BWRAP = "/usr/bin/bwrap"
ISOLATION_SCHEMA = "check-cell-isolation.v1"
_RUNTIME_ROOTS = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc", "/opt")
_INNER = "import sys; sys.path.insert(0, '/trusted'); from agentos.runner.check_cell_isolation import execute; execute()"


def require_available(request: dict) -> None:
    from . import fly_verify as cell, verify
    if (sys.platform != "linux" or os.geteuid() != 0
            or os.environ.get(verify.VERIFICATION_CONTAINMENT_ENV) != verify.MACHINE_CELL_PROVIDER
            or not os.access(BWRAP, os.X_OK)):
        raise cell.CheckCellError("check_cell.isolation_unavailable")
    # An isolated network namespace supplies loopback. External networking
    # would require a separately provisioned interface; never share the cell's.
    if request["network"] or request["destinations"]:
        raise cell.CheckCellError("check_cell.isolation_network_unavailable")
    cwd, output = Path(request["cwd"]), Path(request["output_root"])
    protected = tuple(Path(root).resolve() for root in _RUNTIME_ROOTS if Path(root).exists())
    if (cwd != cwd.resolve() or output != output.resolve()
            or cwd == Path("/") or output == Path("/")
            or cwd.is_relative_to(output) or output.is_relative_to(cwd)
            or any(cwd.is_relative_to(root) or output.is_relative_to(root)
                   or root.is_relative_to(cwd) or root.is_relative_to(output) for root in protected)):
        raise cell.CheckCellError("check_cell.isolation_paths_invalid")


def namespace_argv(*, work: Path, candidate: Path, output: Path, cwd: Path) -> list[str]:
    """A fresh root, not a read-only view of sibling scratch or Unix sockets."""
    argv = [BWRAP, "--die-with-parent", "--new-session", "--unshare-pid",
            "--unshare-ipc", "--unshare-uts", "--unshare-net", "--cap-add", "ALL",
            "--tmpfs", "/"]
    for root in _RUNTIME_ROOTS:
        path = Path(root)
        if path.is_symlink():
            argv.extend(("--symlink", os.readlink(path), root))
        elif path.exists():
            argv.extend(("--ro-bind", root, root))
    argv.extend(("--proc", "/proc", "--dev", "/dev", "--perms", "01777", "--tmpfs", "/tmp",
                 "--tmpfs", "/run", "--dir", "/var/tmp",
                 "--bind", str(candidate), str(cwd),
                 "--bind", str(output), str(output),
                 "--bind", str(work), "/control",
                 "--ro-bind", str(Path(__file__).resolve().parents[1]), "/trusted/agentos",
                 "--chdir", str(cwd),
                 "--clearenv", "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin",
                 "--setenv", "HOME", "/control", "--setenv", "LC_ALL", "C",
                 "--setenv", "AGENTOS_VERIFICATION_CONTAINMENT", "machine-cell",
                 sys.executable, "-I", "-B", "-c", _INNER))
    return argv


def snapshot_candidate(request: dict, work: Path) -> tuple[Path, str, dict]:
    """Copy bytes and independent Git objects, binding both ends to the source."""
    from . import verify
    source = Path(request["cwd"])
    head = request["head_commit"]
    identity = verify._tracked_worktree_identity(source, head)
    refs = verify._git_reference_state(source, tracked_ref_names=tuple(request["tracked_ref_names"]))
    if not verify._worktree_clean(source):
        raise OSError("isolated candidate is not clean")
    target = work / "candidate"
    shutil.copytree(source, target, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    # Trusted Git only: no hooks, fsmonitor, alternates or hardlinks to the
    # source. Copy every ref so explicitly tracked refs retain their identity.
    pack = verify._history_git(source, "pack-objects", "--stdout", "--all", "--revs",
                               stdin=f"{head}\n{request['base_commit']}\n".encode())
    object_format = verify._history_git(source, "rev-parse", "--show-object-format").decode().strip()
    verify._history_git(target, "init", "-q", "--template=", f"--object-format={object_format}", harden=False)
    verify._history_git(target, "index-pack", "--stdin", stdin=pack)
    for line in verify._history_git(source, "for-each-ref", "--format=%(objectname) %(refname)").decode().splitlines():
        value, name = line.split(" ", 1)
        verify._history_git(target, "update-ref", name, value)
    (target / ".git" / "HEAD").write_text(
        "ref: " + refs["branch"] + "\n" if refs["branch"] else head + "\n")
    verify._history_git(target, "read-tree", head)
    if (verify._tracked_worktree_identity(target, head) != identity
            or verify._git_reference_state(target, tracked_ref_names=tuple(request["tracked_ref_names"])) != refs):
        raise OSError("isolated candidate copy identity differs")
    return target, identity, refs


def isolated_parent(terminal: dict) -> dict:
    from .fly_verify import CheckCellError
    proof = terminal.get("isolation")
    if (not isinstance(proof, dict) or proof.get("schema") != ISOLATION_SCHEMA
            or proof.get("namespaces") != ["mnt", "pid", "ipc", "uts", "net"]
            or proof.get("candidate_unchanged") is not True
            or not isinstance(proof.get("parent"), dict)):
        raise CheckCellError("check_cell.isolation_unproven")
    return proof["parent"]


def execute() -> None:
    """Inside the namespace, before any candidate code can be launched."""
    from . import fly_verify as cell
    request = cell._read_record(Path("/control/inner.json"))
    if request is None:
        raise cell.CheckCellError("check_cell.isolation_request_missing")
    # Assert the actual namespaces differ from the outer collector. Failure
    # precedes _run, including its dependency preparation launch.
    namespaces = ("mnt", "pid", "ipc", "uts", "net")
    if any(os.readlink(f"/proc/self/ns/{name}") == request["outer_namespaces"][name]
           for name in namespaces):
        raise cell.CheckCellError("check_cell.isolation_unavailable")
    cell._enable_cell_descendant_reaping()
    result, facts = cell._run(request["request"])
    facts["isolation"] = {"schema": ISOLATION_SCHEMA, "namespaces": list(namespaces),
                          "parent": cell._process_identity(os.getpid()), "candidate_unchanged": True}
    cell._write_record(Path("/control/inner-result.json"), {"result": result, "facts": facts})


def collect(argv=None) -> int:
    """Distinct trusted collector entry point; the serial main is untouched."""
    from . import fly_verify as cell, verify
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 3 or args[0] != "run-isolated" or not cell._COMMAND_ID.fullmatch(args[2]):
        return 64
    action, staged, command_id = args
    work = Path(cell.WORK_ROOT + command_id)
    encoded = Path(staged).read_bytes()
    Path(staged).unlink()
    try:
        payload = json.loads(encoded)
    except ValueError:
        payload = {}
    record = {"protocol": cell.CELL_PROTOCOL, "command_id": command_id, "action": action,
              "operation_id": payload.get("operation_id") if isinstance(payload, dict) else None,
              "image": payload.get("image") if isinstance(payload, dict) else None,
              "request_sha256": hashlib.sha256(encoded).hexdigest(),
              "parent": cell._process_identity(os.getpid()), "started_at": time.time()}
    cell._write_record(work / cell.LAUNCH_RECORD, {"schema": cell.CELL_LAUNCH_SCHEMA, **record})
    terminal = {"schema": cell.CELL_TERMINAL_SCHEMA, **record, "run_user": None,
                "command": None, "result": None, "output": None}
    try:
        # Reuse the exact serial request validation and credential probe;
        # the outer request digest continues to bind the opt-in action.
        if not isinstance(payload, dict) or payload.get("action") != action:
            raise ValueError("check_cell.request_invalid: action")
        request = cell._trusted_request({**payload, "action": "run"}, action="run", command_id=command_id)
        require_available(request)
        os.umask(0o022)
        candidate, identity, refs = snapshot_candidate(request, work)
        output = Path(request["output_root"]) / ("isolated-" + command_id)
        output.mkdir(mode=0o755, parents=True, exist_ok=False)
        inner_request = {**request, "output_root": str(output)}
        cell._write_record(work / "inner.json", {"request": inner_request,
            "outer_namespaces": {name: os.readlink(f"/proc/self/ns/{name}")
                                 for name in ("mnt", "pid", "ipc", "uts", "net")}})
        launched = subprocess.run(namespace_argv(work=work, candidate=candidate, output=output,
                                                cwd=Path(request["cwd"])),
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if launched.returncode:
            raise cell.CheckCellError("check_cell.isolation_unavailable: "
                                      + launched.stderr.decode(errors="replace")[-200:])
        inner = cell._read_record(work / "inner-result.json")
        if inner is None:
            raise cell.CheckCellError("check_cell.isolation_result_missing")
        source = Path(request["cwd"])
        if (verify._tracked_worktree_identity(source, request["head_commit"]) != identity
                or verify._git_reference_state(source, tracked_ref_names=tuple(request["tracked_ref_names"])) != refs
                or not verify._worktree_clean(source)):
            raise cell.CheckCellError("check_cell.isolation_candidate_changed")
        terminal.update(inner["facts"], result=inner["result"], collector={"exit_code": 0, "error": None})
    except Exception as exc:
        terminal["collector"] = {"exit_code": 1, "error": f"{type(exc).__name__}: {exc}"[:400]}
    finally:
        # bwrap waits for namespace init. Its exit kills every contained
        # process; only then is this command's private candidate discarded.
        shutil.rmtree(work / "candidate", ignore_errors=True)
    terminal["descendants_collected"] = True
    terminal["ended_at"] = time.time()
    cell._write_record(work / cell.TERMINAL_RECORD, terminal)
    return 0
