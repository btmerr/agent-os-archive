# Agent OS claim lexicon

Product copy must select a term defined here. It must not invent a stronger or
more marketable synonym. A claim describes an achieved, observable mechanism;
it is not an aspiration.

| Term | Definition | Measurable guarantee | Enforcing component | Use instead of |
| --- | --- | --- | --- | --- |
| `trusted-host` | The operator controls the machine, process configuration, and credentials. | Process ownership and deployment configuration can be inspected on the host. | `agentos/service.py`; deployment service configuration | “zero trust” |
| `write-contained` | File writes are limited to the worktree, run directory, declared extra roots, and temporary roots. | A write outside those roots fails at the OS sandbox boundary. | `agentos/runner/sandbox.py`; `agentos/runner/codex.py`; `agentos/runner/linux_sandbox.py` (Linux) | “sandboxed” |
| `read-contained` | File reads are limited to explicitly permitted roots. | A read outside those roots fails at the OS sandbox boundary. | No current engine adapter; reserved definition in `agentos/claims.py` | “private filesystem” |
| `egress-contained` | The engine sandbox denies network egress for agent actions when the mission has `network=false`. | Codex receives `sandbox_workspace_write.network_access=false`; network-enabled runs do not receive this claim. | `agentos/runner/codex.py` | “offline” |
| `runtime-bounded` | A run has a hard wall deadline plus inherited kernel ceilings for CPU time, process creation, and open files. | The supervisor kills the complete provider process group at the approved deadline; a trusted launcher acknowledges successful POSIX limit application before provider exec. Resident memory is not included. | `agentos/runner/supervisor.py`; `agentos/runner/resource_exec.py`; `agentos/runner/resources.py` | “resource-isolated” |
| `isolated` | Write, read, and egress containment are all enforced for the same run. | All three component claims are observed; no current engine achieves this term. | Composition rule in `agentos/claims.py` | “hermetic” |
| `independently-reviewed` | A separate eligible provider reviews the exact produced diff with blocking power. | The graph records the requested and actual reviewer and its verdict. | `agentos/service.py` review gate | “independently certified” |
| `locally-integrity-checked` | The local append-only graph hash chain verifies. | Recomputing the local chain reports HEALTHY or exposes the mismatch as BROKEN. | `agentos/graph.py`; rendered by `agentos/evidence.py` | “immutable proof” |
| `signed` | A cryptographic identity signs the evidence and the signature verifies. | Signature verification succeeds over the evidence digest. Agent OS does not currently achieve this. | No current component; reserved definition in `agentos/claims.py` | “authenticated evidence” |
| `externally-anchored` | An independent external system records the evidence digest. | The external record resolves to the same digest. Agent OS does not currently achieve this. | No current component; reserved definition in `agentos/claims.py` | “independently witnessed” |

Claude, Grok, Kimi, Muse, OpenCode, and Hermes are `write-contained` but egress is
`uncontained`; CLI web-tool restrictions are not OS-level egress denial, and
Hermes ignores the network flag. Codex is `write-contained` and
`egress-contained` when `network=false`. Current engines are not
`read-contained` or `isolated`.

The executor egress cell (`scope.executor_egress=scoped`, staged and off by
default; `agentos/runner/egress.py`) runs the eligible engines (excluding Hermes)
and codex behind a
loopback-only Seatbelt profile with a per-run allow-list proxy that admits
only the engine's own API hosts and the mission's declared destinations. The
run directory's `egress.json` and `egress.log` are the evidence for one run.
The engine terms above are not re-graded by that switch until the cell has
carried canaries and missions; this paragraph describes the mechanism, not a
claim.

On Linux the same two boundaries come from different parts
(`agentos/runner/linux_sandbox.py`). Bubblewrap binds the root filesystem
read-only and makes only the worktree, the run directory, the declared engine
state directories, and a private `/tmp` writable. The host reports this
wrapper only after a real write inside and outside a sandbox behaves as
required; otherwise it reports the wrapper unavailable and gives the reason.
The cell's kernel half runs the engine as a dedicated uid and loads an
nftables table that rejects every packet from that uid except loopback. The
table counts only after a probe datagram sent as that uid is refused by the
kernel. Engine adapters on a Linux host launch through bubblewrap with the
same write roots; a local launch refuses the egress cell, because only a root
launcher can give the run its own uid. On a Fly worker the remote launcher
runs both halves: the engine runs as the image's run uid inside bubblewrap,
behind the rule, and reaches its API only through the run's proxy. The rule
filters IP traffic only. The engine still shares the network namespace, so
Unix domain sockets (abstract ones, and path sockets it can reach) stay open
to it, where the Seatbelt cell allows them only under the writable roots
(RR-019 in `docs/SECURITY_THREAT_MODEL.md`). As with the Seatbelt cell, the
engine terms above are not re-graded until the Linux path has carried
canaries and missions; this paragraph describes the mechanism, not a claim.

`workflow.mode=high_assurance` version 1 forces that scoped cell for its own
local runs and requires protected acceptance plus different-provider review.
Version 2 also requires a fail-closed runtime-limit plan. A qualifying v2 run
may earn `write-contained`, `egress-contained`, `runtime-bounded`, and
`independently-reviewed`. It does not yet earn `read-contained`, `isolated`,
`signed`, or `externally-anchored`. One-run credential pipes prevent durable
request and receipt serialization but do not earn a credential-isolation claim:
the provider process and descendants may still read the credential.

The evidence level is capped at `locally-integrity-checked`. Chain health is
reported alongside the level. A local hash chain is neither a signature nor an
external anchor.

<!-- BEGIN DEFINITION-OF-BANNED-TERMS -->
The following spellings are banned product claims and appear here only so tests
can define the rejection rule: `tamper-proof`, `auditor-grade`,
`network-disabled`, `air-gapped`, and `fully-sandboxed`.
<!-- END DEFINITION-OF-BANNED-TERMS -->
