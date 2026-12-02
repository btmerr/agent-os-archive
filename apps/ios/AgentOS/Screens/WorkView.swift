import SwiftUI

/// The attention surface (Direction A recomposed for one-object-per-
/// screen): needs-you decisions first, planning jobs on the stove,
/// then active missions. Deep-link arrivals land here — missions push
/// the detail screen, decisions scroll to and outline the exact card.
struct WorkView: View {
    @Environment(AppStore.self) private var store
    @Environment(\.grid) private var grid
    @Environment(\.dynamicTypeSize) private var typeSize
    @Environment(\.dismiss) private var dismiss

    @State private var path: [String] = []
    @State private var highlightedDecision: String?
    @State private var highlightClear: Task<Void, Never>?
    @State private var showSettings = false

    private let ownsNavigation: Bool
    private let showsDismissButton: Bool
    private let initialDecisionID: String?

    init(
        ownsNavigation: Bool = true,
        showsDismissButton: Bool = true,
        initialDecisionID: String? = nil
    ) {
        self.ownsNavigation = ownsNavigation
        self.showsDismissButton = showsDismissButton
        self.initialDecisionID = initialDecisionID
    }

    var body: some View {
        Group {
            if ownsNavigation {
                NavigationStack(path: $path) { content }
            } else {
                content
            }
        }
        .sheet(isPresented: $showSettings) {
            NavigationStack { SettingsView() }
                .presentationBackground(DS.bg)
        }
    }

    private var content: some View {
        ScrollViewReader { proxy in
            ScrollView {
                VStack(alignment: .leading, spacing: 0) {
                    sections
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.bottom, 12)
            }
            .refreshable { await store.refreshAll() }
            .onChange(of: store.arrival) { _, arrival in
                consume(arrival, proxy: proxy)
            }
            .onChange(of: store.decisions) { _, decisions in
                // A cold-start deep link can land before the
                // list loads; scroll once the card exists.
                if let target = highlightedDecision,
                   decisions.contains(where: { $0.id == target }) {
                    proxy.scrollTo(target, anchor: .center)
                }
            }
            .task {
                if let initialDecisionID {
                    highlightedDecision = initialDecisionID
                    proxy.scrollTo(initialDecisionID, anchor: .center)
                }
                consume(store.arrival, proxy: proxy)
            }
        }
        .background(DS.bg)
        .navigationTitle("Operations")
        .navigationBarTitleDisplayMode(.large)
        .toolbar {
            if showsDismissButton {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Done") { dismiss() }
                }
            }
            ToolbarItemGroup(placement: .topBarTrailing) {
                if !typeSize.isAccessibilitySize {
                    projectMenu
                }
                Button { showSettings = true } label: {
                    Image(systemName: "gearshape")
                }
                .accessibilityLabel("Settings")
            }
        }
        .navigationDestination(for: String.self) { missionID in
            MissionDetailView(missionID: missionID)
        }
    }

    @ViewBuilder
    private var projectChoices: some View {
        Button("All projects") {
            Task { await store.focusRepository("") }
        }
        if !store.repositoryChoices.isEmpty {
            Divider()
            ForEach(store.repositoryChoices, id: \.root) { choice in
                Button(choice.label) {
                    Task { await store.focusRepository(choice.root) }
                }
            }
        }
    }

    private var projectMenu: some View {
        Menu {
            projectChoices
        } label: {
            HStack(spacing: grid.cell / 2) {
                Text(store.selectedProjectLabel)
                    .font(.body.weight(.semibold))
                    .foregroundStyle(DS.ink)
                    .lineLimit(1)
                Image(systemName: "chevron.down")
                    .font(.caption2.weight(.semibold))
                    .foregroundStyle(DS.inkDim)
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(
            "Project focus, \(store.selectedProjectLabel)")
    }

    private var accessibleProjectMenu: some View {
        Menu {
            projectChoices
        } label: {
            HStack(alignment: .firstTextBaseline, spacing: grid.cell) {
                VStack(alignment: .leading, spacing: grid.row / 4) {
                    Text("Project")
                        .font(grid.dense)
                        .foregroundStyle(DS.inkDim)
                    Text(store.selectedProjectLabel)
                        .font(grid.denseBold)
                        .foregroundStyle(DS.ink)
                        .multilineTextAlignment(.leading)
                }
                Spacer(minLength: grid.cell)
                Image(systemName: "chevron.up.chevron.down")
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(DS.inkDim)
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(
            "Project focus, \(store.selectedProjectLabel)")
        .accessibilityHint("Choose which project Operations shows")
    }

    private var brainOperatorStatus: JSONValue? {
        store.brainStatus?["roles"]?["operator"]
    }

    private var brainRepositoryMismatch: String? {
        guard !store.selectedRepositoryRoot.isEmpty,
              let brainRoot = store.brainStatus?["repo_root"]?.string,
              !brainRoot.isEmpty,
              brainRoot != store.selectedRepositoryRoot else { return nil }
        return "Brain is attached to \(Format.repoName(brainRoot))."
    }

    // MARK: Sections (attention order is the law)

    @ViewBuilder
    private var sections: some View {
        if typeSize.isAccessibilitySize {
            accessibleProjectMenu
                .gridPad(cols: 2, rows: 0.5)
            HairlineDivider()
        }
        if let error = store.lastError {
            VStack(alignment: .leading, spacing: grid.row / 2) {
                ErrorBanner(message: error.message)
                if store.missionCollectionUnavailable {
                    ActionButton(
                        title: "Try Again",
                        busy: store.isRefreshing
                    ) {
                        Task { await store.refreshAll() }
                    }
                }
            }
                .gridPad(cols: 2, rows: 0.5)
        }
        if let error = store.missionPageError {
            ErrorBanner(message: error.message)
                .gridPad(cols: 2, rows: 0.5)
        }
        if !store.selectedRepositoryRoot.isEmpty,
           !store.repositories.isEmpty,
           !store.knownRepos.contains(store.selectedRepositoryRoot) {
            ErrorBanner(
                message: "This project is no longer linked. Choose another project.")
                .gridPad(cols: 2, rows: 0.5)
        }

        director
        HairlineDivider()

        if !store.missionCollectionUnavailable || !store.decisions.isEmpty {
            SectionHeader(title: "needs you", amberCount: store.attentionCount)
                .gridPad(rows: 0.5)
        }
        if !store.hasLoadedDecisions {
            HStack(spacing: grid.cell) {
                ProgressView()
                Text("Loading decisions…")
                    .font(grid.body)
                    .foregroundStyle(DS.inkDim)
            }
            .gridPad(cols: 2, rows: 0.5)
        } else if let error = store.decisionsError {
            VStack(alignment: .leading, spacing: grid.row / 2) {
                ErrorBanner(message: error.message)
                ActionButton(title: "Try Again", busy: store.isRefreshing) {
                    Task { await store.refreshAll() }
                }
            }
            .gridPad(cols: 2, rows: 0.5)
        }
        if store.hasLoadedDecisions, store.decisionsError == nil,
           store.decisions.isEmpty && store.reviewMissions.isEmpty {
            if !store.missionCollectionUnavailable {
                EmptyStateRow(text: "Nothing needs you.")
            }
        } else {
            ForEach(store.decisions) { decision in
                DecisionCardView(
                    decision: decision,
                    highlighted: highlightedDecision == decision.id,
                    actionFirst: true,
                    onOpenMission: { path.append($0) })
                    .gridPad(cols: 2, rows: 0.5)
                    .id(decision.id)
            }
            ForEach(store.reviewMissions) { mission in
                MissionRow(mission: mission)
            }
        }

        let stove = store.jobs.filter { $0.isActive || $0.status == "error" }
        if !stove.isEmpty || store.jobsError != nil {
            SectionHeader(title: "on the stove")
                .gridPad(rows: 0.5)
            if let error = store.jobsError {
                VStack(alignment: .leading, spacing: grid.row / 2) {
                    ErrorBanner(message: error.message)
                    if store.decisionsError == nil {
                        ActionButton(title: "Try Again", busy: store.isRefreshing) {
                            Task { await store.refreshAll() }
                        }
                    }
                }
                .gridPad(cols: 2, rows: 0.5)
            }
            ForEach(stove) { job in
                JobRow(job: job)
            }
        }

        if !store.missionCollectionUnavailable {
            let queued = store.activeMissions.filter { $0.admission?.status == "queued" }
            let active = store.activeMissions.filter { $0.admission?.status != "queued" }
            // The collection is bounded: never imply completeness, including
            // after History has loaded one or more older pages.
            let missionsTitle = store.missionCountSummary
                .map { "missions · \($0)" } ?? "missions"
            SectionHeader(title: missionsTitle)
                .gridPad(rows: 0.5)
            if active.isEmpty && queued.isEmpty {
                EmptyStateRow(text: "No active missions.")
            } else {
                ForEach(active) { mission in
                    MissionRow(mission: mission)
                }
            }
            if !queued.isEmpty {
                SectionHeader(title: "queue lane", amberCount: queued.count)
                    .gridPad(rows: 0.5)
                ForEach(queued.sorted { ($0.admission?.position ?? 0) < ($1.admission?.position ?? 0) }) { mission in
                    MissionRow(mission: mission)
                }
            }
        }
    }

    private var director: some View {
        VStack(alignment: .leading, spacing: grid.row / 2) {
            let enabled = store.brainStatus?["enabled"]?.boolValue == true
            let reachability = store.brainReachability
            let goal = brainOperatorStatus?["goal"]
                ?? brainOperatorStatus?["standing_intent"]
            NavigationLink {
                BrainView()
            } label: {
                VStack(alignment: .leading, spacing: grid.row / 3) {
                    HStack(alignment: .top) {
                        if typeSize.isAccessibilitySize {
                            VStack(alignment: .leading, spacing: grid.row / 4) {
                                StatusToken(state: brainToken(
                                    enabled: enabled, reachability: reachability))
                                brainModeLabel(enabled: enabled, reachability: reachability)
                            }
                        } else {
                            HStack(spacing: grid.cell) {
                                StatusToken(state: brainToken(
                                    enabled: enabled, reachability: reachability))
                                brainModeLabel(enabled: enabled, reachability: reachability)
                            }
                        }
                        Spacer(minLength: grid.cell)
                        Image(systemName: "chevron.right")
                            .font(.body.weight(.semibold))
                            .foregroundStyle(DS.inkDim)
                            .dynamicTypeSize(...DynamicTypeSize.accessibility1)
                    }
                    Text(goal?["statement"]?.string
                         ?? "No active goal. Open Brain to set one.")
                        .font(.headline)
                        .foregroundStyle(DS.ink)
                        .lineLimit(typeSize.isAccessibilitySize ? nil : 2)
                    if let status = goal?["status"]?.string {
                        Text(status)
                            .font(DSType.caption.font)
                            .foregroundStyle(DS.inkDim)
                    }
                    if let mismatch = brainRepositoryMismatch {
                        Text(mismatch)
                            .font(DSType.caption.font)
                            .foregroundStyle(DS.amber)
                    }
                    if let reason = brainReachabilityReason(reachability) {
                        Text(reason)
                            .font(DSType.caption.font)
                            .foregroundStyle(DS.amber)
                            .lineLimit(typeSize.isAccessibilitySize ? nil : 2)
                    }
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Open Brain conversation")
        }
        .gridPad(cols: 2, rows: 0.5)
    }

    /// "Brain off" only when a fresh status says so. A Brain we could not
    /// reach, or whose last status is stale, is a different condition and
    /// must not read as stopped.
    private func brainToken(
        enabled: Bool, reachability: AppStore.BrainReachability
    ) -> StateStyle {
        switch reachability {
        case .live:
            stateStyle(enabled ? "RUNNING" : "FAILED")
        case .stale:
            stateStyle(enabled ? "RUNNING" : "FAILED").asStale
        case .unknown, .unreachable:
            stateStyle("")
        }
    }

    private func brainModeLabel(
        enabled: Bool, reachability: AppStore.BrainReachability
    ) -> some View {
        let mode = "\(brainOperatorStatus?["transport"]?.string ?? "brain") · \(store.brainStatus?["mode"]?.string ?? "interactive")"
        let text: String = switch reachability {
        case .live: enabled ? mode : "Brain off"
        case .stale: enabled ? "last known · \(mode)" : "last known · Brain off"
        case .unknown: "Brain status not loaded yet"
        case .unreachable: "Brain unreachable"
        }
        return Text(text)
            .font(DSType.caption.font)
            .foregroundStyle(DS.inkDim)
            .lineLimit(typeSize.isAccessibilitySize ? nil : 1)
    }

    private func brainReachabilityReason(
        _ reachability: AppStore.BrainReachability
    ) -> String? {
        switch reachability {
        case .live, .unknown: nil
        case .stale(let message): "Latest status check failed: \(message)"
        case .unreachable(let message): message
        }
    }

    // MARK: Deep-link arrival

    /// Web parity (cockpit followHash): missions push the detail;
    /// decisions scroll to the card and outline it — instant on,
    /// 4s hold, 150ms fade (the fade lives on the card).
    private func consume(_ arrival: DeepLink?, proxy: ScrollViewProxy) {
        guard let arrival else { return }
        store.arrival = nil
        switch arrival {
        case .mission(let id):
            path.append(id)
        case .decision(let id):
            highlightClear?.cancel()
            highlightedDecision = id
            proxy.scrollTo(id, anchor: .center)
            highlightClear = Task {
                try? await Task.sleep(for: .seconds(4))
                guard !Task.isCancelled else { return }
                highlightedDecision = nil
            }
        case .node:
            // Generic graph nodes are handled by the graph surface on web;
            // the native app keeps the arrival rather than misrouting home.
            break
        }
    }
}

// MARK: - Job row ("on the stove")

/// One planning job: status chip + dim meta; errors add the one-line
/// detail and a retry verb.
private struct JobRow: View {
    let job: PlanningJob
    @Environment(AppStore.self) private var store
    @Environment(\.grid) private var grid
    @Environment(\.dynamicTypeSize) private var typeSize
    @State private var actionFeedback: String?
    @State private var actionFailed = false

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            if typeSize.isAccessibilitySize {
                VStack(alignment: .leading, spacing: grid.row / 4) {
                    StatusToken(state: stateStyle(job.status))
                    Text(meta)
                        .font(grid.dense)
                        .foregroundStyle(DS.inkDim)
                    jobAction
                }
            } else {
                HStack(spacing: grid.cell) {
                    StatusToken(state: stateStyle(job.status))
                    Text(meta)
                        .font(grid.dense)
                        .foregroundStyle(DS.inkDim)
                        .lineLimit(1)
                    Spacer(minLength: 0)
                    jobAction
                }
            }
            if job.status == "error", let detail = job.error?.detail?.display {
                Text(detail)
                    .font(DSType.caption.font)
                    .foregroundStyle(DS.red)
                    .lineLimit(typeSize.isAccessibilitySize ? nil : 3)
            }
            if job.status == "error" && !job.canRetry &&
                job.retryUnavailableReason == "idea_retired" {
                Text("Idea closed · retry unavailable")
                    .font(grid.dense)
                    .foregroundStyle(DS.inkDim)
                    .lineLimit(typeSize.isAccessibilitySize ? nil : 1)
            }
            if let mix = job.engineMix {
                Text(mix.line)
                    .font(grid.dense)
                    .foregroundStyle(DS.inkDim)
                    .lineLimit(typeSize.isAccessibilitySize ? nil : 2)
            }
            if let actionFeedback {
                Text(actionFeedback)
                    .font(DSType.caption.font)
                    .foregroundStyle(actionFailed ? DS.red : DS.inkDim)
                    .lineLimit(typeSize.isAccessibilitySize ? nil : 3)
                    .accessibilityLabel(actionFeedback)
            }
        }
        .gridPad(cols: 2, rows: 0.25)
        .task {
            #if DEBUG
            if job.canRetry,
               UserDefaults.standard.string(
                forKey: "agentos-prove-job-retry") != nil {
                handle(
                    await store.retryJob(job.id),
                    success: "Retry requested.",
                    failure: "Retry couldn’t start")
            }
            #endif
        }
    }

    @ViewBuilder
    private var jobAction: some View {
        if job.canRetry {
            ActionButton(title: "Retry",
                         busy: store.pending.contains(job.id)) {
                Task {
                    handle(
                        await store.retryJob(job.id),
                        success: "Retry requested.",
                        failure: "Retry couldn’t start")
                }
            }
        } else if job.canDismiss {
            ActionButton(title: "Dismiss",
                         busy: store.pending.contains(job.id)) {
                Task {
                    handle(
                        await store.dismissJob(job.id),
                        success: "Planning item dismissed.",
                        failure: "Dismiss couldn’t finish")
                }
            }
        }
    }

    private func handle(
        _ outcome: AppStore.ActionOutcome,
        success: String,
        failure: String
    ) {
        switch outcome {
        case .ok:
            actionFeedback = success
            actionFailed = false
        case .info(let message):
            actionFeedback = message
            actionFailed = false
        case .needsOverride(let message), .failed(let message):
            actionFeedback = "\(failure). \(message)"
            actionFailed = true
        }
    }

    private var meta: String {
        var parts: [String] = []
        if let kind = job.kind { parts.append(kind) }
        if let seconds = job.elapsedSeconds { parts.append("\(Int(seconds))s") }
        if let association = job.association?.id {
            parts.append(String(association.prefix(8)))
        }
        return parts.isEmpty
            ? String(job.id.prefix(8)) : parts.joined(separator: " · ")
    }
}

// MARK: - Mission row

/// Direction-A list item: token line, one-line title, dim meta line,
/// hairline below. The whole row pushes the mission — no chevron.
private struct MissionRow: View {
    let mission: MissionSummary
    @Environment(\.grid) private var grid
    @Environment(\.dynamicTypeSize) private var typeSize

    var body: some View {
        VStack(spacing: 0) {
            NavigationLink(value: mission.missionId) {
                VStack(alignment: .leading, spacing: 4) {
                    if typeSize.isAccessibilitySize {
                        VStack(alignment: .leading, spacing: 4) {
                            StatusToken(state: stateStyle(mission.renderedState))
                            Text(idAndEngine)
                                .font(DSType.receipt.font)
                                .foregroundStyle(DS.inkDim)
                        }
                    } else {
                        HStack(spacing: 8) {
                            StatusToken(state: stateStyle(mission.renderedState))
                            Text(idAndEngine)
                                .font(DSType.receipt.font)
                                .foregroundStyle(DS.inkDim)
                                .lineLimit(1)
                            Spacer(minLength: 0)
                        }
                    }
                    if let reference = mission.missionRef {
                        Text(reference.label)
                            .font(DSType.narrative.font)
                            .foregroundStyle(DS.ink)
                            .lineLimit(typeSize.isAccessibilitySize ? nil : 2)
                    } else {
                        Text(mission.title)
                            .font(DSType.narrative.font)
                            .foregroundStyle(DS.ink)
                            .lineLimit(typeSize.isAccessibilitySize ? nil : 2)
                    }
                    Text(metaLine)
                        .font(DSType.caption.font)
                        .foregroundStyle(DS.inkDim)
                        .lineLimit(typeSize.isAccessibilitySize ? nil : 1)
                }
                .padding(.horizontal, 16)
                .padding(.vertical, 10)
                .frame(maxWidth: .infinity, alignment: .leading)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            HairlineDivider().padding(.leading, 16)
        }
    }

    private var idAndEngine: String {
        var parts = [String(mission.missionId.prefix(8))]
        if let engine = mission.engine { parts.append(engine) }
        parts.append(mission.executionHost ?? "local")
        return parts.joined(separator: " · ")
    }

    private var metaLine: String {
        if let admission = mission.admission, admission.status == "queued" {
            let position = admission.position.map { "#\($0)" } ?? "queued"
            let seconds = max(0, admission.waitAgeSeconds ?? 0)
            let age = seconds < 60 ? "\(seconds)s" : seconds < 3600 ? "\(seconds / 60)m" : "\(seconds / 3600)h"
            return "\(position) · waiting \(age) · \(admission.reason ?? "repository queue")"
        }
        if let blocked = mission.blockedReason, !blocked.isEmpty {
            return Format.shorteningULIDs(blocked)
        }
        if let stamp = mission.updatedAt,
           let relative = Format.relative(stamp) {
            return relative
        }
        return "—"
    }
}
