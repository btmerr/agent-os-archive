# Compact Build decision audit

## Scope

The compact web Work → Builds → Build detail → approval path was exercised at
390 × 844 against the deterministic browser fixture. The review used the
current Work / Builds / Library design authority and checked hierarchy,
decision reachability, exact-specification access, action wording, compact
overflow, keyboard operation, and approval/start recovery behavior.

## Finding and disposition

| Finding | Severity | Before | Disposition |
|---|---:|---|---|
| The Build detail opened with a large raw goal and the real approval action below it. “Answer now” jumped into the middle of a multi-screen technical specification rather than to a usable choice. | P1 | Build detail, jump target | Fixed locally. The current action now follows the Build title, the primary approval is visible in the first compact viewport, exact binding fields live in a named disclosure, and the raw requested change is subordinate. |
| Web decision labels exposed raw option values (`revise`, `discard`) instead of the human labels used by native iOS. | P2 | jump target | Fixed locally with `Request changes` and `Discard Build`; action semantics and API values are unchanged. |
| An incomplete approval specification could hide safety-critical missing fields when complete specifications became collapsed. | P1 regression caught in proof | Browser harness | Fixed before handoff. Incomplete specifications expand automatically, retain the alert, show `Not recorded` binding values, and keep approval disabled. |

## Result

Repaired compact decision

The page now uses progressive disclosure without weakening the approval
contract: the exact specification remains before the decision controls in the
DOM, every field is reachable, incomplete specifications fail visibly open,
and the approval/start and recovery requests are unchanged.

## Interaction proof

- `python3 tools/verify_work_browser.py` — PASS.
- Keyboard activation opens the exact specification and activates Request
  changes.
- Approval records the decision, attempts Build start, and exposes truthful
  recovery if start fails.
- Complete specifications start collapsed; incomplete specifications start
  expanded with one alert and disabled approval.
- Long content at 390 px and 320 px has no page, goal, or proof overflow.

## Explicit omissions

- This is simulator/browser proof, not a physical-device claim.
- Touch exploration and screen-reader output were not available in the locked
  Mac session. The harness covers semantic roles, names, keyboard operation,
  target sizing, and DOM order, but not VoiceOver speech or real-device touch.
- No production deploy or live graph mutation was performed.
