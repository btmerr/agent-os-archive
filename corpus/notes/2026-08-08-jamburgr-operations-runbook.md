# jamburgr operations runbook

This note records jamburgr-specific macOS recovery observations from 2026-08-08. The current persistent Linux core operator path is documented in docs/OPERATIONS.md, section Linux core on Fly. Do not assume that the laptop is still the primary service authority or that the core shares the home LAN; verify the selected host and current repository configuration before using the host-specific procedures below.
## Failure signature and cause

The reboot failure has a distinctive split-network signature:

- the tailnet reports jamburgr as `offline, last seen Nm ago`;
- SSH to its Tailscale IP times out; and
- `jamburgr.local` still answers on the home LAN.

This means the machine is reachable, but its GUI login session has not started.
On jamburgr, both Tailscale and the `claude` engine's login-keychain credential
depend on that session and remain unavailable at the macOS login window.
`codex`, `grok`, and `kimi` use on-disk file authentication instead, so they
continue to work over SSH without a GUI login. Do not diagnose this signature
as a host outage or rotate credentials before checking the login session.

## Recovery and power checks

Connect through the LAN-backed SSH alias:

```sh
ssh jamburgr-live
```

The alias targets LAN mDNS `jamburgr.local`, logs in as `btmerr`, and uses
`~/.ssh/jamburgr_remote_mac_ed25519`. The account has passwordless `sudo`. A TCP
connection to port 22 also wakes a sleeping Mac through the Bonjour sleep proxy;
that can recover ordinary sleep, but it cannot create the GUI session after a
reboot.

Once connected, distinguish sleep from reboot and confirm the power posture:

```sh
last reboot shutdown | head -5
pmset -g
```

The expected settings are `sleep 0`, `displaysleep 0`, and `womp 1`. Recent
`reboot` output plus the split-network signature points to the login-window
condition. If there was no reboot, retrying the LAN SSH connection may be all
that is needed to wake the host.

After an operator logs into the GUI, confirm that Tailscale returns and perform
a real authenticated invocation of each engine needed for upcoming work.
Executable/version health alone is not proof that an engine can authenticate.

## Durable reboot fix

Enable GUI auto-login for the `btmerr` account on jamburgr under **System
Settings > Users & Groups**. Auto-login lets unattended reboots recreate the
GUI session and therefore self-heal Tailscale, the login keychain used by
`claude`, and user LaunchAgents.

This trades unattended recovery for physical-access security: anyone with the
machine can enter the account after reboot. Apply it only with the owner's
acceptance of that exposure and the machine's existing disk and physical
controls. Until auto-login is enabled, treat `claude` as effectively local-only
on jamburgr after an unattended reboot; `codex`, `grok`, and `kimi` remain the
SSH-safe engines because their credentials are files rather than GUI-session
keychain entries.

## Dispatch routing

The August 8 configuration used destination `jamburgr-live` in
`<state-root>/hosts.json`, so dispatch from the laptop followed LAN mDNS.
That recipe assumes the dispatch host can reach the home LAN and has the SSH
alias and key. It is not a routing instruction for the Fly core. Inspect the
current host record and the selected dispatch host before applying this
historical recovery recipe; keep destination, alias and key configuration
consistent.

## Health verification

For the historical laptop-hosted setup, this command inspected its configured
Agent OS state root. Use the current core operations procedure for Fly; a local
result does not describe the remote core:

```sh
python3 -c 'import json; from agentos.paths import state_root; from agentos.runner.remote import SSHTransport, diagnose_hosts; print(json.dumps(diagnose_hosts(state_root(), SSHTransport()), indent=2, sort_keys=True))'
```

Healthy output has top-level `status: "healthy"`; jamburgr has `reachable:
true`, `clone_ready: true`, and every configured engine has `status: "healthy"`.
Also check `clock_skew_ok: true`, the expected `origin`, and a plausible `head`.
A healthy engine row includes `login_probe: "credential_free"`: this probe only
runs the engine's `--version` command and proves executable availability, **not
live authentication**. Follow it with a minimal real provider invocation for
each engine required by a mission, especially `claude` after reboot.

## Successor verification substrate

`tools/setup-jamburgr-linux-vm.sh` converges the Linux guest for the successor
isolation tier described in
`corpus/notes/2026-08-08-remote-host-tier-decision.md`. That guest is the planned
verification substrate; it does not change this runbook's current macOS
Seatbelt-over-SSH recovery and routing procedure, does not activate the guest
as Agent OS dispatch capacity, and does not touch `hosts.json` or the
historical 2026-10-15 Seatbelt-over-SSH reminder (`corpus/notes/2026-08-08-remote-host-tier-decision.md`)
in any way.

The script is idempotent and convergent: it compares the guest's observed
Lima configuration and dispatch-key authorization to the declared state on
every run, and only mutates on drift. Run it on jamburgr, as `btmerr`:

```sh
DISPATCH_PUBKEY_FILE=/path/to/new_dispatch_key.pub \
DISPATCH_PUBKEY_FINGERPRINT='SHA256:...' \
bash setup-jamburgr-linux-vm.sh
```

**Inputs.** `VM_NAME`, `VM_TYPE`, `CPUS`, `MEM_GIB`, `DISK_GIB` (a declared
*minimum* -- a larger existing disk satisfies it and is never shrunk),
`SSH_FWD_PORT`, `INSTALL_NODE`, and `AUTOSTART` tune the declared guest state
and its LaunchAgent, exactly as before. `DISPATCH_PUBKEY_FILE` (path to a
single public key) and `DISPATCH_PUBKEY_FINGERPRINT` (its expected
`ssh-keygen -lf` fingerprint) are required on every run and are validated --
empty, malformed, multi-key, or fingerprint-mismatched input is rejected
before the guest's authorization changes at all. `DISPATCH_PROOF` is only
set on the second invocation of a key rotation (see below).

**Audit output.** Each run prints, per stage, whether the guest already
matched the declared state, what drift it reconciled (and through which
noninteractive `limactl edit` flags), or why it refused to converge. A
refusal (wrong VM type, unexpected host mounts, or a Lima configuration the
script cannot structurally interpret) always prints the observed drift and a
concrete recovery action, and never stops, deletes, recreates, or overwrites
guest data to force success.

**Proof-gated dispatch-key rotation.** The guest's `authorized_keys` has one
clearly marked, script-owned block (`# BEGIN agentos-dispatch-key ... # END
agentos-dispatch-key`); every byte outside it -- including the owner's own
personal key, if present -- is preserved untouched. Rotating to a new
dispatch key is a two-invocation procedure:

1. Run the script with the new `DISPATCH_PUBKEY_FILE`/`DISPATCH_PUBKEY_FINGERPRINT`.
   If a different key is currently the sole managed key, the script *stages*
   the rotation: both the prior and the new key are added to the managed
   block (dispatch keeps working with either key), and it prints a bounded
   challenge and the exact command to retrieve it through the forwarded port
   using the **new** private key, e.g.:

   ```sh
   ssh -p 2222 -o IdentitiesOnly=yes -i /path/to/new_private_key \
       btmerr@127.0.0.1 cat .agentos-dispatch-challenge
   ```

2. Rerun the script with `DISPATCH_PROOF` set to exactly that output. Only
   then does the script reduce the managed block to the new key alone and
   retire the prior one. An empty, wrong, or expired proof leaves both keys
   staged and changes nothing; rerunning without `DISPATCH_PROOF` reissues a
   fresh challenge.

**Ambiguous legacy-key recovery.** If the guest has SSH keys in
`authorized_keys` that predate this script's marker block, the script
refuses to guess whether they are script-owned and refuses convergence,
listing the ambiguous lines. Recovery: `limactl shell agentvm` in, and either
delete the lines you no longer want, or mark each one you want kept by
adding this exact comment line immediately above it:

```
# jamburgr-legacy-key (owner-reviewed, keep, unmanaged)
```

Then rerun the script; classified legacy keys are preserved and no longer
block convergence.

**Rollback / console access.** `limactl shell agentvm` uses Lima's own
built-in SSH identity, entirely independent of the dispatch-key
`authorized_keys` block this script manages. It remains available for
recovery even if a dispatch key is wrong, staged, or mid-rotation -- use it
to inspect or hand-repair `~/.ssh/authorized_keys` if a rotation needs to be
aborted or a mistake needs correcting.

**Required live post-delivery proof.** Successful test runs and a clean
convergence report are not proof the dispatch path actually works. After
running the script on jamburgr, prove the chain end-to-end from wherever the
new dispatch private key lives:

```sh
ssh -p 2222 -o IdentitiesOnly=yes -i /path/to/new_private_key \
    btmerr@127.0.0.1 uname -a   # expect a Linux response
```

This package converges the guest and its dispatch-key authorization only. It
does not activate the guest as Agent OS dispatch capacity or change routing
-- that remains future mission-series work (see the NEXT STEPS the script
itself prints).
