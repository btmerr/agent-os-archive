"""Operator commands for the Fly core that operators kept retyping by hand.

Each one replaces a recipe that lived in an operator's private notes:

- ``core_sql``: run a read-only query on the core database through the
  ``aos_readonly`` login (never the administration login, never as root).
- ``stack_dump``: dump every thread of the worker, Brain or serve process with
  ``sys.remote_exec`` and ``faulthandler`` through one consistent procedure.
  Signal-handler availability differs between processes and startup states.
- ``codex_login``: log Codex in again on a Fly worker Machine. It holds the
  host lease on the core so no run or idle sweep touches the Machine, starts
  it, runs the device login in the operator's terminal, releases the hold and
  requalifies the pool.

``docs/runbooks/`` explains when to use each. The ``run`` argument exists so
tests can record the commands instead of reaching Fly.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import urllib.request
import uuid

CORE_APP = "agentos-core"
STATE = "/data/agentos"
#: Heartbeat files that name each process's pid on the core.
PID_SOURCES = {
    "worker": f"{STATE}/worker-heartbeat.json",
    "brain": f"{STATE}/brain-heartbeat.json",
}
SERVE_PATTERN = "agentos.core_supervisor .*--child serve"
#: Enter the code the core runs: the code-swap release in live-path
#: (agentos/code_swap.py), else the image at /opt/agentos.
LIVE_CODE = (f'cd "$(cat {STATE}/releases/live-path 2>/dev/null || echo /opt/agentos)"'
             ' && export PYTHONPATH="$PWD"')
_READ_ONLY = re.compile(r"\s*(select|with|explain|show|table|values)\b", re.IGNORECASE)
#: Holds one Fly host lease until a marker file appears or 25 minutes pass.
HOLD_PROGRAM = (
    "import os,sys,time\n"
    "from pathlib import Path\n"
    "from agentos.runner.host_lease import HostLease\n"
    "name,marker=sys.argv[1],sys.argv[2]\n"
    "lease=HostLease(Path('/data/agentos'),name)\n"
    "deadline=time.time()+25*60\n"
    "held=False\n"
    "try:\n"
    "    while time.time()<deadline and not os.path.exists(marker):\n"
    "        if not held and lease.acquire(0):\n"
    "            held=True; print('held',name,flush=True)\n"
    "        time.sleep(1)\n"
    "finally:\n"
    "    if held: lease.release()\n"
    "    Path(marker+'.released').touch()\n"
)


def _core(command: str, *, run, user: str = "agentos", app: str = CORE_APP, capture: bool = True):
    argv = ["fly", "ssh", "console", "-a", app, "-u", user, "-C", f"sh -c {shlex.quote(command)}"]
    return run(argv, capture_output=capture, text=True, check=False)


def core_sql(sql: str, *, run=subprocess.run, app: str = CORE_APP) -> int:
    """Send SQL through the read-only database login, not a psql script."""
    if not _READ_ONLY.match(sql):
        print("refused: core-sql runs SELECT, WITH, EXPLAIN, SHOW, TABLE or VALUES only")
        return 2
    encoded = base64.b64encode(sql.encode()).decode()
    result = _core(f"psql -X -v ON_ERROR_STOP=1 \"$(cat {STATE}/readonly.dsn)\" "
                   f"-At -F ' | ' -c \"$(printf %s {encoded} | base64 -d)\"",
                   run=run, app=app)
    print((result.stdout or "").rstrip("\n"))
    if result.returncode:
        print((result.stderr or "").rstrip("\n"))
    return result.returncode


def stack_dump(process: str, *, run=subprocess.run, app: str = CORE_APP) -> int:
    """Print every thread's stack of one core process."""
    if process == "serve":
        pid = f"$(pgrep -f '{SERVE_PATTERN}' | head -1)"
    elif process in PID_SOURCES:
        pid = (f"$(python3 -c \"import json;print(json.load(open('{PID_SOURCES[process]}'))['pid'])\")")
    else:
        print(f"refused: process must be one of serve, {', '.join(PID_SOURCES)}")
        return 2
    prefix = f"/tmp/agentos-stack-{uuid.uuid4().hex}"
    script_path, output_path = prefix + ".py", prefix + ".txt"
    script = (f"import faulthandler\nwith open('{output_path}', 'w') as output:\n"
              "    faulthandler.dump_traceback(output, all_threads=True)\n")
    encoded = base64.b64encode(script.encode()).decode()
    command = (f"set -e; umask 077; trap 'rm -f {script_path} {output_path}' EXIT; "
               f"printf %s {encoded} | base64 -d > {script_path}; "
               f"python3 -c \"import sys; sys.remote_exec({pid}, '{script_path}')\"; "
               f"for i in 1 2 3 4 5 6 7 8 9 10; do [ -s {output_path} ] && break; sleep 1; done; "
               f"cat {output_path}")
    result = _core(command, run=run, app=app)
    print((result.stdout or "").rstrip("\n"))
    if result.returncode:
        print((result.stderr or "").rstrip("\n"))
    return result.returncode


def _api() -> tuple[str, str]:
    base = os.environ.get("AGENTOS_BASE_URL", "http://192.0.2.10:4747").rstrip("/")
    token = os.environ.get("AGENTOS_AGENT_TOKEN") or (
        Path.home() / ".local/state/agent-os-v1/agent-token").read_text().strip()
    return base, token


def requalify(host: str, engine: str, *, opener=urllib.request.urlopen) -> dict:
    """Release a parked engine pool on one host through the agent API."""
    base, token = _api()
    request = urllib.request.Request(
        f"{base}/api/agent/v1/hosts/{host}/engines/{engine}/requalify", data=b"{}", method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with opener(request, timeout=300) as response:
        return json.load(response)


def codex_login(host: str, *, app: str, machine: str, run=subprocess.run,
                requalify_pool=requalify) -> int:
    """Hold the host, start its Machine, log Codex in interactively, release, requalify."""
    prefix = f"/tmp/agentos-login-{uuid.uuid4().hex}"
    marker, script, log = prefix + ".done", prefix + ".py", prefix + ".log"
    encoded = base64.b64encode(HOLD_PROGRAM.encode()).decode()
    try:
        held = _core(f"umask 077; printf %s {encoded} | base64 -d > {script} && "
                     f"{LIVE_CODE} && nohup python3 {script} {shlex.quote(host)} {marker} "
                     f"> {log} 2>&1 & sleep 8; cat {log}", run=run)
        if held.returncode or f"held {host}" not in (held.stdout or "").splitlines():
            print(f"refused: could not hold the {host} lease; a run may be using it. Try again later.")
            status = 3
        else:
            started = run(["fly", "machine", "start", machine, "-a", app], capture_output=True, text=True, check=False)
            status = started.returncode
            if status:
                print((started.stderr or "the worker Machine did not start").rstrip())
            else:
                print("Open https://auth.openai.com/codex/device and enter the code shown below.")
                login = run(["fly", "ssh", "console", "--app", app, "--machine", machine, "-u", "agentos", "--pty",
                             "-C", "env HOME=/data/home codex login --device-auth"], check=False)
                status = login.returncode
    finally:
        released = _core(f"touch {marker}; for i in 1 2 3 4 5 6 7 8 9 10; do "
                         f"[ -e {marker}.released ] && break; sleep 1; done; "
                         f"[ -e {marker}.released ] && rm -f {marker} {marker}.released {script} {log}", run=run)
    if released.returncode:
        print("the lease release was not confirmed; nothing was requalified")
        return released.returncode
    if status:
        print("the device login did not finish; nothing was requalified")
        return status
    print(json.dumps(requalify_pool(host, "codex")))
    return 0
