# Agent OS — native iOS app

The native app uses Work / Builds / Library, with Note and Canvas inside Work
and Operator destinations reachable from the product surfaces. Design authority
is `docs/design/DESIGN_SYSTEM.md` and `docs/design/work-canvas-builds/`.
The theme tokens are generated from the transitional native appendix in
`DESIGN_SYSTEM.md` by `tools/gen_ios_tokens.py` and checked by
`tests/test_ios_theme.py`. Retained simulator coverage and its omissions live
in `docs/design/ios-proof/current/manifest.json`; it is not physical-device proof.

- Uses both `/api/agent/v1/*` and `/api/v1/*` through the bearer-authenticated
  `APIClient`. The configured server URL and token live in Settings; the token
  is stored in Keychain. Access to a tailnet server requires Tailscale on the
  device. Obtain the token from the selected installation, not an unrelated
  local state root.
- `AgentOS.xcodeproj` is generated — never committed, never hand-edited.
  `project.yml` is the authority; the signing team id lives in
  `Signing.xcconfig` so Xcode GUI edits can't be lost.

There is no CI runner for this app — Xcode only exists on Brian's Mac, so the
proof is Mac-native and mission-scoped instead of hosted. `tools/verify_ios_contract.py`
inspects a mission's changed paths; when they touch `apps/ios/AgentOS/`,
`apps/ios/project.yml`, or the Python modules that shape the
`/api/agent/v1/missions` and `/api/agent/v1/decisions` payloads
(`agentos/server.py`, `agentos/service.py`), it regenerates the ignored
project with `xcodegen` and runs `xcodebuild test` against the logic-only
`AgentOSContractTests` target — no signing, no simulator app launch. That
target decodes captured, versioned JSON fixtures
(`apps/ios/AgentOSContractTests/Fixtures/`) through the real
`MissionPage` / `MissionDetail` / `Decision` Codable models: a valid payload
proves a clean decode, a deliberately shape-broken payload proves a typed
`DecodingError` (not a crash), and a background-`Task.detached` decode
proves the models' Sendable/actor-isolation contract holds. Any diff outside
that surface skips Xcode entirely. Regenerate the fixtures from the live
server projections with:

```bash
python3 tools/verify_ios_contract.py --regenerate-fixtures
```

`tests/test_ios_contract.py` fails if the checked-in fixtures drift from
what the server currently emits, keeping native and web payload vocabulary
version-bound. The plain compile check below still works locally for any
other change:

```bash
cd apps/ios && xcodegen
xcodebuild -project AgentOS.xcodeproj -scheme AgentOS \
  -destination 'generic/platform=iOS Simulator' CODE_SIGNING_ALLOWED=NO build
```

## Simulator (no signing needed)

```bash
cd apps/ios
xcodegen                       # regenerate after any file add/remove
xcodebuild -project AgentOS.xcodeproj -scheme AgentOS \
  -destination 'platform=iOS Simulator,name=iPhone 17 Pro' \
  -derivedDataPath .build CODE_SIGNING_ALLOWED=NO build
xcrun simctl boot "iPhone 17 Pro" || true
open -a Simulator
xcrun simctl install booted .build/Build/Products/Debug-iphonesimulator/AgentOS.app
xcrun simctl launch booted com.btm.agentos
xcrun simctl openurl booted "agentos://decision/<id>"   # deep-link check
```

For action testing against deterministic fixtures, run this existing fixture
server from the repository root:

```bash
python3 tools/verify_work_browser.py --serve-only
```

Set the simulator app's server URL to `http://127.0.0.1:8767` and token to
`proof-token`. The simulator shares the Mac's loopback. This server uses its
own fixture records; it does not start the production service or use the real
graph. For product screenshot proof, build with `AGENTOS_ENABLE_APNS=NO` so
system notification permission UI does not obscure the capture. See
`docs/design/ios-proof/current/README.md` for the existing capture procedure.

## First device install (once, ~10 minutes, needs Brian)

1. Xcode → Settings → Accounts → “+” → sign in with an Apple ID
   (creates the free Personal Team; a paid team removes the 7-day
   profile expiry).
2. `cd apps/ios && xcodegen && open AgentOS.xcodeproj` → target AgentOS
   → Signing & Capabilities → check “Automatically manage signing”,
   pick the team.
3. iPhone on USB, unlocked → trust the Mac → Settings → Privacy &
   Security → Developer Mode → on (reboots).
4. Select the phone as run destination → ⌘R. After install: Settings →
   General → VPN & Device Management → trust the developer app.
5. Copy the 10-char team id from the Signing pane into
   `Signing.xcconfig` (`DEVELOPMENT_TEAM = XXXXXXXXXX`) so CLI builds
   sign from then on.
6. In the app: Settings → paste the agent token
   (`cat ~/.local/state/agent-os-v1/agent-token | pbcopy` on the Mac,
   paste on the phone via Universal Clipboard) → test connection
   (Tailscale VPN must be on).

## Subsequent device installs (pure CLI; also the weekly re-sign)

```bash
cd apps/ios && xcodegen
xcodebuild -project AgentOS.xcodeproj -scheme AgentOS \
  -destination 'platform=iOS,name=woopsies' \
  -derivedDataPath .build -allowProvisioningUpdates build
xcrun devicectl device install app --device woopsies \
  .build/Build/Products/Debug-iphoneos/AgentOS.app
xcrun devicectl device process launch --device woopsies com.btm.agentos
```

Free-team profiles expire after 7 days — the app stops launching until
the two commands above are re-run (phone on USB, unlocked). The PWA
remains the backstop.

## APNs registration

The checked-in `Signing.xcconfig` enables registration with
`AGENTOS_ENABLE_APNS = YES`, sandbox APNs environment and the device signing
entitlements. `project.yml` places that setting in the app bundle.
`PushRegistration` checks the bundle setting before registering. The Build
detail view requests permission contextually; an already authorized device can
register during app configuration. Enabling the build setting alone does not prove provider
credentials, device permission or delivery readiness.

The existing device setup requires a push-capable signing profile and the
server APNs configuration documented in `docs/OPERATIONS.md`. Production
provisioning must match the APNs environment. These remain owner-controlled
configuration steps; this guide does not change credentials or enable a
provider. Free-team or simulator fixture builds can explicitly override
`AGENTOS_ENABLE_APNS=NO`. The checked-in default is not disabled.

When enabled and permission is granted, iOS posts its stable client-generated
device ID, bundle ID, APNs environment and token to `/api/v1/push/devices`
through the bearer-authenticated client. The append-only event records the
token fingerprint. Native PostgreSQL stores the mutable token registration in
`agentos.push_registrations` through `agentos/storage/push_registry.py`; the
legacy SQLite implementation uses `operational.db`. Rotation and removal do
not rewrite fingerprint history.

Notification categories offer Review, Revise, Defer, Resume and View result
labels, but their actions only foreground the unlocked app at the exact deep
link. They never answer, approve or resume a Build from the notification.
Links use `agentos://decision/<id>` or `agentos://mission/<id>`. Live Activities,
ActivityKit, Dynamic Island and client delivery receipts are not implemented
by this bridge. Tests use stub transports and do not establish live APNs delivery.

## Fonts

Commit Mono v1.143 (OFL-1.1) is vendored at
`AgentOS/Resources/Fonts/` by `tools/fetch_commit_mono.py` (tag-pinned,
sha256-checked; license ships in the bundle). If the fonts are ever
missing the app falls back to SF Mono and Settings shows a dim
“font fallback” banner.
