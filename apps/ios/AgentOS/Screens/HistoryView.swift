import Foundation
import SwiftUI

/// Settled missions (store.historyMissions is already terminal-filtered:
/// FAILED / CANCELLED, including their displayed merged/superseded outcomes).
/// Draft-ready work remains in Needs You until the outcome is settled. The
/// three-line Direction-A row pushes MissionDetailView. Web parity:
/// app.js renderHistory.
struct HistoryView: View {
    @Environment(AppStore.self) private var store
    @Environment(\.grid) private var grid
    @Environment(\.dismiss) private var dismiss
    @Environment(\.dynamicTypeSize) private var typeSize
    @State private var query = ""

    private let ownsNavigation: Bool
    private let showsDismissButton: Bool

    init(ownsNavigation: Bool = true, showsDismissButton: Bool = true) {
        self.ownsNavigation = ownsNavigation
        self.showsDismissButton = showsDismissButton
    }

    var body: some View {
        Group {
            if ownsNavigation {
                NavigationStack { content }
            } else {
                content
            }
        }
    }

    private var content: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                if store.missionCollectionUnavailable {
                    historyUnavailable
                } else {
                    if !store.selectedRepositoryRoot.isEmpty {
                        Text("Project · \(store.selectedProjectLabel)")
                            .font(grid.dense)
                            .foregroundStyle(DS.inkDim)
                            .gridPad(cols: 2, rows: 0.5)
                            .accessibilityLabel(
                                "Filtered to project \(store.selectedProjectLabel)")
                    }
                    if store.historyMissions.isEmpty {
                        EmptyStateRow(
                            text: store.hasMoreMissions
                                ? "No settled missions in the loaded page."
                                : "No settled missions yet.")
                    } else if visibleHistory.isEmpty {
                        ContentUnavailableView.search(text: query)
                            .frame(maxWidth: .infinity, minHeight: 8 * grid.row)
                    } else {
                        ForEach(visibleHistory) { mission in
                            NavigationLink {
                                MissionDetailView(missionID: mission.missionId)
                            } label: {
                                row(mission)
                            }
                            .buttonStyle(.plain)
                            HairlineDivider()
                        }
                    }
                    paginationFooter
                }
                Color.clear.rowFrame(1)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .background(DS.bg)
        .refreshable { await store.refreshAll() }
        .navigationTitle("History")
        .navigationBarTitleDisplayMode(.inline)
        .searchable(text: $query, prompt: "Search History")
        .toolbar {
            if showsDismissButton {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Done") { dismiss() }
                }
            }
        }
        .toolbarBackground(DS.bg, for: .navigationBar)
    }

    private var historyUnavailable: some View {
        ContentUnavailableView {
            Label("History unavailable", systemImage: "exclamationmark.triangle")
        } description: {
            Text(store.lastError?.message
                 ?? "Mission history couldn’t be loaded.")
        } actions: {
            Button("Try Again") {
                Task { await store.refreshAll() }
            }
            .buttonStyle(.borderedProminent)
        }
        .frame(maxWidth: .infinity, minHeight: 16 * grid.row)
    }

    @ViewBuilder
    private var paginationFooter: some View {
        if store.isLoadingMoreMissions {
            HStack(spacing: grid.cell) {
                ProgressView()
                Text("Loading older missions…")
                    .font(grid.dense)
                    .foregroundStyle(DS.inkDim)
            }
            .gridPad(cols: 2, rows: 0.5)
            .frame(maxWidth: .infinity, alignment: .leading)
            .accessibilityElement(children: .combine)
        } else if let error = store.missionPageError {
            VStack(alignment: .leading, spacing: grid.row / 2) {
                Text(error.message)
                    .font(grid.dense)
                    .foregroundStyle(DS.red)
                Button("Retry loading older missions") {
                    Task { await store.retryMissionPagination() }
                }
                .font(grid.denseBold)
            }
            .gridPad(cols: 2, rows: 0.5)
            .frame(maxWidth: .infinity, alignment: .leading)
        } else if store.hasMoreMissions {
            Button {
                Task { await store.loadMoreMissions() }
            } label: {
                HStack {
                    Text("Load older missions")
                    Spacer(minLength: grid.cell)
                    if let total = store.missionPagination?.total {
                        Text("\(store.loadedMissionCount) / \(total)")
                            .foregroundStyle(DS.inkDim)
                    }
                }
                .font(grid.denseBold)
                .frame(maxWidth: .infinity, alignment: .leading)
                .contentShape(Rectangle())
                .gridPad(cols: 2, rows: 0.5)
            }
            .buttonStyle(.plain)
            .accessibilityHint("Loads the next page without replacing missions already shown")
        }
    }

    private func row(_ mission: MissionSummary) -> some View {
        HStack(alignment: .center, spacing: grid.cell) {
            VStack(alignment: .leading, spacing: grid.row / 3) {
                Text(mission.title)
                    .font(.body.weight(.semibold))
                    .foregroundStyle(DS.ink)
                    .lineLimit(typeSize.isAccessibilitySize ? nil : 2)
                    .frame(maxWidth: .infinity, alignment: .leading)
                let metadata = meta(mission)
                if typeSize.isAccessibilitySize {
                    VStack(alignment: .leading, spacing: grid.row / 4) {
                        StatusToken(
                            state: stateStyle(
                                mission.renderedState, merged: mission.isMerged))
                        if !metadata.isEmpty {
                            Text(metadata)
                                .font(.caption)
                                .foregroundStyle(DS.inkDim)
                        }
                    }
                } else {
                    HStack(spacing: grid.cell) {
                        StatusToken(
                            state: stateStyle(
                                mission.renderedState, merged: mission.isMerged))
                        if !metadata.isEmpty {
                            Text(metadata)
                                .font(.caption)
                                .foregroundStyle(DS.inkDim)
                                .lineLimit(1)
                        }
                    }
                }
            }
            Image(systemName: "chevron.right")
                .font(.caption.weight(.semibold))
                .foregroundStyle(DS.inkDim)
                .dynamicTypeSize(...DynamicTypeSize.accessibility1)
        }
        .gridPad(cols: 2, rows: 0.5)
        .frame(maxWidth: .infinity, alignment: .leading)
        .contentShape(Rectangle())
    }

    private func meta(_ mission: MissionSummary) -> String {
        var parts: [String] = []
        if let root = mission.repository?.root, !root.isEmpty {
            parts.append(Format.repoName(root))
        }
        if let relative = Format.relative(mission.updatedAt) {
            parts.append(relative)
        }
        return parts.joined(separator: " · ")
    }

    private var visibleHistory: [MissionSummary] {
        let needle = query.trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
        guard !needle.isEmpty else { return store.historyMissions }
        return store.historyMissions.filter { mission in
            [mission.title, mission.renderedState, mission.repository?.root]
                .compactMap { $0 }
                .joined(separator: " ")
                .lowercased()
                .contains(needle)
        }
    }
}
