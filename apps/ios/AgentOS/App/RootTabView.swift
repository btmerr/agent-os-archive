import SwiftUI

enum AppTab: String, CaseIterable, Identifiable {
    case work, builds, library

    var id: String { rawValue }
    /// Sentence-case product labels (the bracketed all-caps was scaffolding).
    var title: String {
        switch self {
        case .work:    return "Work"
        case .builds:  return "Builds"
        case .library: return "Library"
        }
    }

    /// Monochrome SF Symbol — the native bar tints the selected one.
    var symbol: String {
        switch self {
        case .work:    return "doc.text"
        case .builds:  return "shippingbox"
        case .library: return "books.vertical"
        }
    }
}

/// Native `TabView` bottom bar — adopts Liquid Glass on iOS 26 and handles
/// the safe area (the old hand-rolled bracket bar was clipped on device).
/// Graph (broken webview) and System (undesigned) were removed; Settings
/// lives behind the gear in the Work nav bar.
struct RootTabView: View {
    @Environment(AppStore.self) private var store
    @Environment(SettingsStore.self) private var settings
    @State private var tab: AppTab = {
        #if DEBUG
        if let raw = UserDefaults.standard.string(forKey: "agentos-tab"),
           let initial = AppTab(rawValue: raw) {
            return initial
        }
        #endif
        return .work
    }()
    @State private var showFirstRun = false

    var body: some View {
        TabView(selection: $tab) {
            Tab(AppTab.work.title, systemImage: AppTab.work.symbol, value: .work) {
                ConsumerWorkView()
            }

            Tab(AppTab.builds.title, systemImage: AppTab.builds.symbol, value: .builds) {
                BuildsView { tab = .work }
            }
            .badge(store.attentionCount)
            Tab(AppTab.library.title, systemImage: AppTab.library.symbol, value: .library) {
                LibraryView()
            }
        }
        .tint(DS.ink)
        .onChange(of: store.arrival) { _, arrival in
            if arrival != nil { tab = .builds }
        }
        .task {
            #if DEBUG
            if UserDefaults.standard.string(forKey: "agentos-work") != nil {
                tab = .work
            } else if UserDefaults.standard.string(forKey: "agentos-build") != nil {
                tab = .builds
            } else if UserDefaults.standard.string(forKey: "agentos-library") != nil {
                tab = .library
            }
            #endif
            if !settings.isConfigured { showFirstRun = true }
        }
        .sheet(isPresented: $showFirstRun) {
            NavigationStack { SettingsView(isFirstRun: true) }
                .presentationBackground(DS.bg)
        }
    }
}
