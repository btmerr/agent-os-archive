import SwiftUI

@main
struct AgentOSApp: App {
    @UIApplicationDelegateAdaptor(PushRegistration.self) private var pushRegistration
    @State private var settings: SettingsStore
    @State private var store: AppStore

    init() {
        let settings = SettingsStore()
        _settings = State(initialValue: settings)
        _store = State(initialValue: AppStore(settings: settings))
    }

    var body: some Scene {
        WindowGroup {
            RootShell()
                .environment(settings)
                .environment(store)
                .task { pushRegistration.configure(settings: settings) }
        }
    }
}

/// Owns the scaled grid (Dynamic Type scales the whole quantum system
/// uniformly), scene-phase lifecycle, and deep-link arrivals.
struct RootShell: View {
    @Environment(AppStore.self) private var store
    @Environment(\.scenePhase) private var scenePhase
    @Environment(\.displayScale) private var displayScale
    @ScaledMetric(relativeTo: .body) private var bodyPt: CGFloat = 13

    var body: some View {
        RootTabView()
            .environment(\.grid, DSGrid(bodyPt: bodyPt, displayScale: displayScale))
            .background(DS.bg.ignoresSafeArea())
            .tint(DS.ink)
            .onChange(of: scenePhase, initial: true) { _, phase in
                if phase == .active {
                    store.becomeActive()
                } else {
                    store.resignActive()
                }
            }
            .onOpenURL { url in
                if let link = DeepLink(url: url) {
                    store.arrival = link
                }
            }
            .task {
                #if DEBUG
                // Simulator proof rig only: `simctl launch … -agentos-link
                // agentos://mission/<id>` — simctl openurl trips the system
                // open-in dialog, which simctl cannot tap through.
                if let raw = UserDefaults.standard.string(forKey: "agentos-link"),
                   let url = URL(string: raw),
                   let link = DeepLink(url: url) {
                    store.arrival = link
                }
                #endif
            }
    }
}
