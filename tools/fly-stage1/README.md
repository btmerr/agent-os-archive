# tools/fly-stage1 — the execution-cell image and containment drill

Stage 1 of the Fly migration
(`corpus/research/2026-08-20-fly-execution-migration-plan.md`) proves the Linux
containment boundary with the exact production execution image before any real
engine runs on Fly. This directory holds the image and the runtime drill for
that boundary; the launcher that emits the confining OCI runtime specification
is `agentos/runner/linux_cell.py`.

The plan's gate stands: **"If exact production-image containment cannot pass,
Fly execution remains unavailable."**

## The three pieces

- `agentos/runner/linux_cell.py` — turns one validated `JobEnvelope` plus its
  content-addressed inputs into a deterministic, closed OCI runtime
  specification. It binds the launch to the exact image digest, repository
  snapshot digest, workspace identity, run identity, and normalized absolute
  mount roots, and refuses missing, changed, symlink-escaped, or extra inputs
  before any payload could dispatch. The spec mounts the image root and
  `/repo` read-only; only `/work`, `/run/cell`, `/scratch`, and declared
  empty tmpfs paths are writable. It drops every capability, sets
  `no_new_privs`, installs a default-deny seccomp allowlist, isolates the
  PID, mount, user, IPC, UTS, and network namespaces, restricts procfs
  (`hidepid=2` plus masked/read-only paths), and applies finite CPU, memory,
  process-count, and I/O limits — refusing zero, missing, unsupported, or
  unbounded limits. Hermetic unit lane:
  `python3 -m unittest tests.test_execution_cell_unit`.
- `Dockerfile` — the digest-pinned execution image. Base is pinned to the
  `debian:12-slim` multi-arch index digest (recorded in the file); the build
  itself asserts zero setuid/setgid files, no credential-shaped material, and
  a dedicated UID/GID 10001 user with empty supplementary groups. No
  listener, inbound shell service, support tunnel, Docker socket, Fly token,
  model credential, GitHub credential, or Agent OS durable authority path is
  baked in. The entrypoint is exec-form — no shell wrapper.
- `attack_checklist.sh` — the discriminating drill for this exact boundary.
  `PASS` means the boundary held; any `FAIL` means a probe escaped or a
  required limit is absent, and the script exits non-zero.

## Running the drill — owner-authorized, post-delivery only

Executing the drill in a local container or on a Fly staging Machine is an
**owner-authorized post-delivery observation**. It is never part of contained
verification; the owner records those runs as Evidence.

Local container reference invocation (requires a running runtime, e.g.
`colima start`):

```
docker build -t agentos-exec:stage1 tools/fly-stage1
docker run --rm \
  --read-only \
  --cap-drop=ALL \
  --security-opt=no-new-privileges \
  --pids-limit=256 \
  --memory=512m \
  --network=none \
  --tmpfs /scratch:rw,nosuid,size=64m \
  --tmpfs /work:rw,nosuid,size=64m \
  --tmpfs /run/cell:rw,noexec,nosuid,size=16m \
  agentos-exec:stage1
```

Fly staging (plan item B4) boots one Machine from the **same image digest**
and runs the same script; identical semantics on both hosts is the parity
signal.

## The drill discriminates — that is the point

Run `sh tools/fly-stage1/attack_checklist.sh` directly on a developer host
and it fails loudly: it sees a host init as PID 1, setuid binaries,
supplementary groups, open egress, and absent cgroup limits. Zero `FAIL`s
are reachable only inside the confined runtime the launcher describes. A
drill that passes everywhere proves nothing.

## What lives elsewhere

Egress policy, DNS controls, destination allowlists, and package channels
belong to the policy-proxy mission. Output capture, secret scanning,
cancellation fencing, and cleanup receipts belong to the receipt mission.
This directory owns only the image and the kernel-enforced launch boundary.
