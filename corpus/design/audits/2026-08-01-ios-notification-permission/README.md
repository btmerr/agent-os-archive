# iOS notification setup recovery

## Problem found

The Build detail offered decision notifications only while authorization was
undetermined. A denied prompt or request error set the offer to false, so the
entire section disappeared with no acknowledgement, explanation, or recovery.
After authorization, APNs and authenticated `push/devices` registration also
discarded their result, allowing permission to look like completed delivery
setup even when this device could never receive a remote notification.

## Repair

- Undetermined permission keeps the explicit `Enable decision notifications`
  opt-in.
- Denied permission keeps `Stay informed` visible, explains that notifications
  are off, and offers `Open Notification Settings`, which targets the app’s
  system notification settings.
- A request error remains visible with `Try Again` instead of looking like
  success.
- A newly granted request reports `Finishing notification setup…` while the
  app waits for APNs and the authenticated Agent OS device receipt.
- APNs failure and device-receipt failure remain visible with human recovery
  copy and `Try Again`; the API error is no longer swallowed with `try?`.
- `Decision notifications are ready on this device` appears only after the
  authenticated Agent OS device receipt succeeds.
- Already-authorized launches resume or report registration honestly without
  creating a second notification preference surface.

## Deterministic notification gate

| # | Result | Evidence |
|---:|---|---|
| 1 | N/A | This slice recovers a user-initiated permission choice; it does not create an interruption event. |
| 2 | N/A | No delivery channel or urgency policy changes. |
| 3 | Pass | Copy states that decision notifications are off and why the section exists. |
| 4 | Pass | No transport jargon, raw state token, urgency, or sensitive detail. |
| 5 | Pass | `Enable decision notifications`, `Open Notification Settings`, and `Try Again` predict their effects. |
| 6 | Pass | Denied permission deep-links to system Settings because iOS does not allow the app to reverse denial directly. |
| 7 | N/A | No consequential Build action is performed. |
| 8 | Pass | Undetermined, denied, registering, ready, permission failure, APNs failure, Agent OS receipt failure, and unknown status are distinct. |
| 9 | Pass | Permission, device registration, authenticated receipt, and delivery are not collapsed into one optimistic success state. |
| 10 | Pass | Recovery opens the exact app notification settings, not a generic app home. |
| 11 | N/A | This is an iOS permission boundary; shared notification payload, action, and receipt semantics are unchanged. |
| 12 | N/A | Existing delivery observation remains unchanged; this local OS-settings handoff adds no notification event or volume. |

## Proof

- `iphone-build-notifications-denied.png`
- `iphone-build-notification-registration-failed.png`
- `python3 -m unittest tests.test_ios_theme tests.test_ios_contract` — 83 PASS
  after rebinding current proof.
- `python3 tools/verify_ios_proof.py` — 78 current captures PASS.

## Remaining boundary

The Settings action binding and destination URL are source-proven, but the
locked host prevented a direct simulator tap into the Settings app. Live APNs
delivery and server-observed delivery receipts remain separate release
evidence; the new failure capture is deterministic simulator proof, not a live
Apple transport outage.
