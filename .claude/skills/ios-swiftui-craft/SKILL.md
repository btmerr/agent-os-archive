---
name: ios-swiftui-craft
description: Modern SwiftUI implementation craft (2025–2026 / iOS 26, Swift 6, Xcode 26) — the Observation framework (@Observable) over legacy ObservableObject, Swift 6 strict-concurrency patterns, custom Liquid Glass (.glassEffect/GlassEffectContainer) and its perf traps, real-time transport choice (poll/SSE/WebSocket/push), APNs + Live Activities rate budget, dense-list performance, accessibility bars, testing, and tooling. Use BEFORE writing or reviewing SwiftUI code, choosing app/state architecture, wiring networking/real-time or push, or setting up the project/toolchain. Verified from Apple primary sources 2026-07; pairs with ios-liquid-glass-design (the design side).
---

# SwiftUI implementation craft (iOS 26 / Swift 6 era)

Implementation companion to `ios-liquid-glass-design`. Encodes the verified
research (Apple docs + WWDC 2025, cross-checked). Do NOT ship modern SwiftUI
on the pre-2023 patterns below.

## State & architecture — use the Observation framework

- **`@Observable` over legacy `ObservableObject`/`@Published`.** With
  `@Observable`, a view re-renders **only when a property its body actually
  reads changes**; an `ObservableObject` view re-renders on ANY `@Published`
  change even one it doesn't read. Real win for **dense/streaming views**
  (log tails, dashboards).
- **Migration mapping:** `@StateObject` → `@State`; `@EnvironmentObject` →
  `@Environment(Type.self)`; `@ObservedObject` → a plain stored property, or
  **`@Bindable`** only when the view needs a two-way binding.
- MVVM is fine now (Observation removed the boilerplate excuse). Reach for
  **TCA only if you genuinely need its testability/composition** — it's not a
  default. (Point-Free's Perception back-ports Observation below iOS 17 if
  needed.)

## Swift 6 strict concurrency

- **Complete concurrency checking is ON by default in Swift 6** — most
  existing code needs adjustment to compile; data-race checks are no longer
  opt-in.
- UI types are `@MainActor`; cross-actor values must be `Sendable`.
- Common trap: a `static let shared` singleton **warns** unless the type is
  `Sendable` or actor-isolated. Fix the type, don't silence the warning.
- Migrate incrementally (per-target/`.swiftLanguageMode`) rather than flipping
  the whole app at once.

## Liquid Glass in code (perf-critical)

- Custom views: **`.glassEffect()`** (Regular variant, capsule default,
  auto-vibrant legible text).
- **Wrap adjacent glass in a `GlassEffectContainer`** — *glass cannot sample
  glass*; nearby glass in different containers renders inconsistently. The
  container gives them a shared sampling region.
- **`glassEffect` is GPU-heavy — keep it OUT of `List`/`LazyVStack` rows and
  high-frequency scroll areas.** Glass belongs on chrome (see
  `ios-liquid-glass-design`), which is exactly where it's cheap.

## Real-time transport (research left this open — decide deliberately)

For live mission logs / "what needs me now" updates, in rough order of
increasing effort/capability:
- **Adaptive polling** (async `URLSession`, backoff when idle): simplest,
  works with the existing agent API, fine for seconds-latency. Current
  baseline.
- **SSE** (one-way server→client stream over HTTP): good fit for append-only
  log tails; simpler than WebSockets.
- **WebSockets:** only if you need bidirectional/low-latency control.
- **Silent push** to wake a fetch: for background freshness, not live UI.

Always: retry with backoff, cancel in-flight on view disappear, keep the
bearer token in Keychain (never UserDefaults), never log tokens.

## Push & glanceability

- **APNs token auth (`.p8` key)** — one key per team, JWT-signed; preferred
  over per-app certs.
- **Live Activities are rate-budgeted:** remotely-updated activities at
  `apns-priority 10` (default) **count against a system hourly budget and get
  throttled** past it; `apns-priority 5` is exempt but delivered
  opportunistically (delayed). `NSSupportsLiveActivitiesFrequentUpdates` raises
  the budget. → Live Activities suit **milestone/state-change** agent status,
  not high-frequency streaming.
- Decision/attention pages → standard high-priority push + `UNUserNotification`;
  a Home Screen **widget** is a good low-cost glanceable "how many need me."

## Dense-list performance

- **`List`** gives free cell reuse/recycling and section semantics — prefer it
  for large, uniform, scrolling data.
- **`LazyVStack` in a `ScrollView`** for custom layouts, but you own reuse;
  watch memory on very long content. Avoid per-row `glassEffect`, heavy
  shadows, and unbounded `.id` churn.

## Accessibility bars (same as the design skill — enforce in code)

WCAG AA contrast (4.5:1 / 3:1); state never color-only (glyph + label
alongside hue); 44×44pt targets; Dynamic Type to ≥200% without overlap.
Verify with the Accessibility Inspector and at the AX text sizes.

## Testing

- **Swift Testing** (`@Test`, `#expect`) is the modern default for unit tests
  — parallel, expressive — over XCTest. XCTest is still required for **UI
  tests** and performance tests. Snapshot tests catch design regressions.

## Tooling & distribution

- **Xcode 26 SDK** is the trigger for automatic Liquid Glass — build against it.
- **SPM** for dependencies. **xcodegen** generates the `.xcodeproj` from
  `project.yml` (keep it out of git; team id + signing live in an `.xcconfig`
  that survives regeneration — GUI pbxproj edits do not).
- Paid team → **TestFlight** for over-the-air distribution; free team → local
  install only, 7-day re-sign. (Agent OS is on a paid team.)

## Anti-patterns to avoid

- `ObservableObject`/`@Published` for new code; massive single view-models.
- Glass on content or inside list rows.
- Blocking the main actor with sync network/IO.
- Color-only state; skipping AX-size testing.
- Tokens in `UserDefaults`; unbounded log retention in memory.

## Sources (primary)

- Migrating to the Observable macro — developer.apple.com/documentation/SwiftUI/Migrating-from-the-observable-object-protocol-to-the-observable-macro
- WWDC25 323 (Build a SwiftUI app with Liquid Glass); WWDC23 Observation
- ActivityKit push (Live Activities budget) — .../activitykit/starting-and-updating-live-activities-with-activitykit-push-notifications
- Token-based APNs — .../usernotifications/establishing-a-token-based-connection-to-apns
- Swift 6 concurrency — hackingwithswift.com/swift/6.0/concurrency; forums.swift.org
- HIG Accessibility — developer.apple.com/design/human-interface-guidelines/accessibility

## Ties

Design authority: `ios-liquid-glass-design`. Full cited research:
`corpus/research/2026-07-ios-world-class-design.md`. Our app: `apps/ios/`.
