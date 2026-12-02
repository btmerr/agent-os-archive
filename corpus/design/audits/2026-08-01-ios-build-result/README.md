# Native Build result action parity

## Finding

The Build projection already emits a guarded `result_action` only when a
delivered change is healthy, reviewable, and safe to open. The web client used
that action. Native iOS ignored it and independently turned any outcome receipt
URL into an `Open pull request` link at the bottom of Build detail. That drift
could expose an action the shared product contract intentionally withheld.

## Repair

Native Build detail now decodes and renders the canonical result action. For a
Ready to review Build, Result appears immediately after the state summary and
before requested outcome, intent trace, progress, and proof. The action keeps
the server label and uses the standard external-link symbol. Outcome receipt
copy may still be shown without a link when no canonical result action exists.

## Current evidence

- Ready to review Build shows
  the complete Build summary and `Open delivered change` as the first
  actionable row with a clear external-link affordance.
- The native source contract requires `open_delivered_change`, renders the
  server label and URL, and rejects the former client-invented pull-request
  link.
- The generic simulator build succeeds and the native theme/contract suite is
  green.

The link was rendered but not opened because the host GUI remained locked. No
physical-device or authenticated external-navigation claim is made.
