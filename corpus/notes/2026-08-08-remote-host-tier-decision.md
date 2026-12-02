# Remote-host isolation tier: interim Seatbelt-over-SSH (owner decision)

STATUS: interim
Decided: 2026-08-08 (owner, in-session "go" on the recorded recommendation)
Historical sunset target: 2026-10-15. The current `interim-remote-tier-seatbelt-ssh` entry lives in `agentos/sunsets.py` and is an advisory maintenance reminder, not a calendar-based release gate. The STATUS line records the isolation-tier decision and must not be changed merely because a date passed.
Successor: microVM/container-class isolation (guest-kernel boundary)
Resolves: queued idea `01KZCG18PW7J` (tier decision was its stated precondition
for un-parking `hosts.json`; the un-park on 2026-08-06 preceded the decision —
this note closes that gap)

## The decision

The jamburgr remote-execution lane runs on **Seatbelt-over-SSH** as an
**interim** isolation tier: `establish_remote_containment` proves the
containment profile on the host before any mission payload ships, and the
supervisor launches inside `sandbox-exec` so the mission and every descendant
inherit kernel containment (`agentos/runner/remote.py`, PR #461, fail-closed).

Idea `01KZCG18PW7J` argues the 2026 baseline for **untrusted** agent code is a
guest-kernel boundary (microVM/container-class), citing kernel-sharing sandbox
escapes. That remains the accepted successor tier. The interim tier is
acceptable now because the workload is not untrusted third-party code: missions
are owner-authored or digest-approved specs against the owner's own
repositories, executed under the same Seatbelt tier and deny-all-egress posture
the local Mac lane uses, with independent review on the guarded lane.

## Historical sunset and current reminder

This decision originally described a mechanical calendar sunset. Current code keeps the `interim-remote-tier-seatbelt-ssh` entry in `agentos/sunsets.py` as advisory maintenance evidence; passing 2026-10-15 does not itself turn the release gate red. Preserve the isolation-tier decision until a qualified successor or superseding owner decision is recorded. When that happens, update STATUS and the reminder deliberately. Epoch compatibility rules remain separate.

## Companion posture changes (same day)

- `hosts.json` `destination` moved from the tailnet alias to `jamburgr-live`
  (LAN mDNS `jamburgr.local`): macOS Tailscale runs in the GUI login session,
  so an unattended reboot strands the tailnet path at the login window —
  observed 2026-08-08 (graceful 08:21 reboot, cause unrecorded). serve and
  jamburgr share the home LAN; dispatch no longer depends on Tailscale.
- Declared capacity (owner-approved, pending state-root write): jamburgr
  `engine_slots` 2 for codex/grok/kimi; local `engine.slots` codex=2 — so the
  #552 declared-capacity scorer can place remote while local still has a free
  slot (load balancing, not overflow). claude stays 1: its keychain credential
  requires a GUI login on jamburgr, so it is a local-only engine in practice
  until auto-login is enabled there.
