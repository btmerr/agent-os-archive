import SwiftUI
import UIKit

/// One mission, fully inspectable: Direction-C field table up top,
/// state-gated verbs (matrix mirrors agentos/web/app.js workbench),
/// and the Direction-B command log below — the humanized stream when
/// the server provides it, a kind/summary timeline fallback otherwise.
/// Never raw JSON.
struct MissionDetailView: View {
    let missionID: String

    @Environment(AppStore.self) private var store
    @Environment(\.grid) private var grid
    @Environment(\.dismiss) private var dismiss
    @Environment(\.dynamicTypeSize) private var typeSize

    @State private var infoLine: String?
    @State private var failure: String?
    @State private var confirmCancel = false
    @State private var overrideDetail: String?
    @State private var overrideReason = ""
    @State private var copiedField: String?
    @State private var payloadModel: String?

    private static let liveStates: Set<String> = [
        "RUNNING", "VERIFYING", "REVIEWING",
    ]
    private let logBlockID = "run-log"

    var body: some View {
        ScrollViewReader { proxy in
            ScrollView {
                VStack(alignment: .leading, spacing: 0) {
                    switch store.missionDetail(missionID) {
                    case .notLoaded, .loading:
                        loadingState
                    case .loaded(let mission):
                        content(mission)
                    case .failed(let error):
                        failedState(error)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            .refreshable { await refresh() }
            .onChange(of: store.streams[missionID]?.count ?? 0) { _, _ in
                proxy.scrollTo(logBlockID, anchor: .bottom)
            }
        }
        .background(DS.bg)
        .navigationTitle("Mission")
        .navigationBarTitleDisplayMode(.inline)
        .toolbarBackground(DS.bg, for: .navigationBar)
        .task { await refresh() }
        .task(id: store.mission(missionID)?.state) { await liveTick() }
    }

    // MARK: Detail load state

    private var loadingState: some View {
        HStack(spacing: grid.cell) {
            ProgressView()
            Text("Loading mission…")
                .font(grid.body)
                .foregroundStyle(DS.inkDim)
        }
        .gridPad(cols: 2, rows: 0.5)
    }

    private func failedState(_ error: AppError) -> some View {
        VStack(alignment: .leading, spacing: grid.row / 2) {
            ErrorBanner(message: error.message)
            ActionButton(title: "Try Again") {
                Task { await refresh() }
            }
        }
        .gridPad(cols: 2, rows: 0.5)
    }

    // MARK: Content

    @ViewBuilder
    private func content(_ m: MissionDetail) -> some View {
        header(m)
            .gridPad(cols: 2, rows: 0.5)
        story(m.story ?? [])
            .gridPad(cols: 2, rows: 0.5)
        fieldTable(m)
            .gridPad(cols: 2, rows: 0.5)
        if let receipt = m.outcomeReceipt {
            outcomeReceipt(receipt)
                .gridPad(cols: 2, rows: 0.5)
        }
        if let hint = m.recoveryHint {
            // Red only when an action is actually recommended; "no recovery
            // action is required" is information, not an error.
            Text(hint.reason)
                .font(grid.body)
                .foregroundStyle(
                    hint.recommendedAction == nil || m.state == "CANCELLED"
                        ? DS.inkDim : DS.red)
                .frame(maxWidth: .infinity, alignment: .leading)
                .gridPad(cols: 2, rows: 0.5)
        }
        if let findings = m.preflight?.elements, !findings.isEmpty {
            SectionHeader(title: "preflight")
                .gridPad(rows: 0.5)
            preflightList(findings)
        }
        if hasActions(m) {
            HairlineDivider()
            actionsRow(m)
                .gridPad(cols: 2, rows: 0.5)
        }
        if let detail = overrideDetail {
            VStack(alignment: .leading, spacing: grid.row / 2) {
                Text(detail).font(grid.dense).foregroundStyle(DS.red)
                TextField("One-line override reason", text: $overrideReason)
                    .textFieldStyle(.roundedBorder)
                HStack {
                    Button("Cancel") { overrideDetail = nil; overrideReason = "" }
                    Button("Override and Approve") { approve(override: true) }
                        .disabled(overrideReason.trimmingCharacters(in: .whitespaces) != overrideReason || overrideReason.isEmpty || overrideReason.count > 240)
                }
            }.gridPad(cols: 2, rows: 0.5)
        }
        if let infoLine {
            Text(infoLine)
                .font(grid.dense)
                .foregroundStyle(DS.inkDim)
                .frame(maxWidth: .infinity, alignment: .leading)
                .gridPad(cols: 2, rows: 0.5)
        }
        if let failure {
            ErrorBanner(message: failure)
                .gridPad(cols: 2, rows: 0.5)
        }
        SectionHeader(title: "run log")
            .gridPad(rows: 0.5)
        logSection(m)
    }

    private func header(_ m: MissionDetail) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: grid.cell) {
                StatusToken(state: stateStyle(m.renderedState))
                Spacer(minLength: 0)
                Text(String(m.missionId.prefix(8)))
                    .font(grid.dense)
                    .foregroundStyle(DS.inkDim)
            }
            Text(m.title)
                .font(grid.bodyBold)
                .foregroundStyle(DS.ink)
                .lineLimit(typeSize.isAccessibilitySize ? nil : 3)
                .lineSpacing(grid.bodyLineSpacing)
            if let blocked = m.blockedReason, !blocked.isEmpty {
                Text(Format.shorteningULIDs(blocked))
                    .font(grid.body)
                    .foregroundStyle(DS.red)
                    .lineSpacing(grid.bodyLineSpacing)
            }
        }
    }

    private func story(_ entries: [MissionDetail.StoryItem]) -> some View {
        VStack(alignment: .leading, spacing: grid.row / 2) {
            ForEach(Array(entries.enumerated()), id: \.offset) { _, entry in
                VStack(alignment: .leading, spacing: 0) {
                    Text(entry.at.flatMap(Format.parseISO).map(Format.timeHM)
                         ?? "Unknown time")
                        .font(grid.dense)
                        .foregroundStyle(DS.inkDim)
                    Text(entry.text)
                        .font(grid.body)
                        .foregroundStyle(DS.ink)
                        .lineSpacing(grid.bodyLineSpacing)
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .accessibilityElement(children: .contain)
        .accessibilityLabel("Mission story")
    }

    // MARK: Field table (Direction-C voice)

    private func fieldTable(_ m: MissionDetail) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            if let repo = repoLine(m) {
                copyableRow(label: "repo", shown: repo,
                            copies: m.mission?.repository?.root, key: "repo")
            }
            if let engine = engineLine(m) {
                PackTextRow(label: "engine", text: engine)
            }
            if let model = payloadModel {
                PackTextRow(label: "model", text: model)
            }
            PackTextRow(label: "host", text: m.executionHost ?? "local")
            if let mix = m.mission?.engineMix {
                PackTextRow(label: "engines", text: mix.line)
            }
            if let digest = m.missionDigest {
                copyableRow(label: "digest",
                            shown: Format.digestShort(digest) ?? digest,
                            copies: digest, key: "digest", dim: true)
            }
            if let spent = m.usage?.spentLine {
                PackTextRow(label: "spent", text: spent)
            }
            if let evidence = m.evidence {
                PackRow(label: "evidence") {
                    let presentation = evidencePresentation(evidence)
                    let commands = evidence.commands ?? 0
                    Label("\(presentation.label) · \(commands) commands",
                          systemImage: presentation.systemImage)
                        .font(grid.body)
                        .foregroundStyle(presentation.color)
                        .accessibilityLabel(
                            "Verification \(presentation.label), \(commands) commands")
                }
            }
            if let review = m.review, review != .null {
                PackRow(label: "review") {
                    Text(reviewLine(review))
                        .font(grid.body)
                        .foregroundStyle(DS.inkDim)
                }
            }
            if let pr = m.pullRequestUrl, let url = URL(string: pr) {
                PackRow(label: "pr") {
                    Link(destination: url) {
                        Text("Open Pull Request")
                            .font(grid.body)
                            .foregroundStyle(DS.ink)
                            .underline()
                    }
                }
            }
            if let successor = m.supersededBy, !successor.isEmpty {
                PackTextRow(label: "superseded by", text: successor)
            }
        }
    }

    private func outcomeReceipt(_ receipt: JSONValue) -> some View {
        VStack(alignment: .leading, spacing: grid.row / 2) {
            SectionHeader(
                title: "outcome receipt · \(receipt["overall"]?.string ?? "in progress")")
            if let claims = receipt["claims"]?.object {
                ForEach(claims.keys.sorted(), id: \.self) { key in
                    let status = claims[key]?["status"]?.string ?? "not recorded"
                    PackRow(label: key.replacingOccurrences(
                        of: "_", with: " ")) {
                        Text(status.replacingOccurrences(of: "_", with: " "))
                            .font(grid.body)
                            .foregroundStyle(
                                status == "confirmed" ? DS.green : DS.amber)
                    }
                }
            }
            if let unresolved = receipt["unresolved_work"]?.array,
               !unresolved.isEmpty {
                Text(unresolved.map(\.display).joined(separator: " "))
                    .font(grid.body)
                    .foregroundStyle(DS.ink)
            }
        }
    }

    private func reviewLine(_ review: JSONValue) -> String {
        let actual = review["reviewer_engine"]?.string ?? "recorded"
        let requested = review["requested_reviewer_engine"]?.string
        let trail = review["fallback_from"]?.array?.compactMap(\.string) ?? []
        var parts = ["actual \(actual)"]
        if let requested { parts.append("requested \(requested)") }
        if !trail.isEmpty { parts.append("fallback \(trail.joined(separator: " → "))") }
        return parts.joined(separator: " · ")
    }

    /// "/Users/owner/agent-os-v1" @ abc12345 → "agent-os-v1 @ abc12345";
    /// the full root is one tap away (copy), per review F2.
    private func repoLine(_ m: MissionDetail) -> String? {
        let root = m.mission?.repository?.root
        let base = m.mission?.repository?.baseCommit
        guard root != nil || base != nil else { return nil }
        var parts: [String] = []
        if let root {
            parts.append(Format.repoName(root))
        }
        if let base {
            parts.append("@ \(String(base.prefix(8)))")
        }
        return parts.joined(separator: " ")
    }

    /// Field row whose full value copies on tap, flashing "copied".
    private func copyableRow(
        label: String, shown: String, copies: String?, key: String,
        dim: Bool = false
    ) -> some View {
        PackRow(label: label) {
            Text(copiedField == key ? "copied" : shown)
                .font(dim ? grid.dense : grid.body)
                .foregroundStyle(dim ? DS.inkDim : DS.ink)
                .lineSpacing(grid.bodyLineSpacing)
                .frame(maxWidth: .infinity, alignment: .leading)
                .contentShape(Rectangle())
                .onTapGesture {
                    guard let copies else { return }
                    UIPasteboard.general.string = copies
                    copiedField = key
                    Task {
                        try? await Task.sleep(for: .seconds(1.2))
                        if copiedField == key { copiedField = nil }
                    }
                }
                .accessibilityHint("copies the full value")
        }
    }

    private func engineLine(_ m: MissionDetail) -> String? {
        var parts: [String] = []
        // The collection row always carries top-level `engine`; the nested
        // mission payload is only present after a detail fetch.
        if let engine = m.engine ?? m.mission?.engine { parts.append(engine) }
        if let label = (m.executionRole ?? m.mission?.executionRole)?.label {
            parts.append(label)
        }
        return parts.isEmpty ? nil : parts.joined(separator: " · ")
    }

    // MARK: Preflight (why approve may need the override)

    private func preflightList(_ findings: [JSONValue]) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            ForEach(Array(findings.enumerated()), id: \.offset) { _, finding in
                Text(finding.display)
                    .font(grid.body)
                    .foregroundStyle(DS.red)
                    .lineSpacing(grid.bodyLineSpacing)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
        .gridPad(cols: 2, rows: 0.5)
    }

    // MARK: Actions (state matrix mirrors app.js workbench)

    private func hasActions(_ m: MissionDetail) -> Bool {
        let state = m.state ?? ""
        return state == "SPEC_READY" || state == "APPROVED"
            || state == "RUNNING"
            || waitingDecision(m) != nil
            || recoveryAction(m) != nil
            || draftURL(m) != nil
    }

    private func actionsRow(_ m: MissionDetail) -> some View {
        let busy = store.pending.contains(m.missionId)
        let state = m.state ?? ""
        let decision = waitingDecision(m)
        let recovery = decision == nil ? recoveryAction(m) : nil
        let draft = draftURL(m)
        // Same accessibility recomposition as the decision card: verb
        // rows stack when single-word buttons can't compress (F9 tail).
        let layout = typeSize >= .accessibility1
            ? AnyLayout(VStackLayout(alignment: .leading, spacing: grid.row / 2))
            : AnyLayout(HStackLayout(spacing: 2 * grid.cell))
        return layout {
            if state == "SPEC_READY" {
                ActionButton(title: "Approve", verb: .commit, busy: busy) {
                    approve()
                }
            }
            if state == "APPROVED" {
                ActionButton(title: "Start Run", verb: .commit, busy: busy) {
                    run(.run)
                }
            }
            if state == "RUNNING" {
                ActionButton(title: "Cancel Run", verb: .destructive, busy: busy) {
                    confirmCancel = true
                }
            }
            if let decision {
                ActionButton(title: "Review Decision", verb: .commit) {
                    store.arrival = .decision(decision.decisionId)
                    dismiss()
                }
            } else if let draft {
                Link(destination: draft) {
                    Text("Review Draft")
                        .font(grid.dense)
                        .foregroundStyle(DS.green)
                        .padding(.horizontal, 2 * grid.cell)
                        .rowFrame(2, alignment: .center)
                        .overlay(Rectangle().strokeBorder(
                            DS.green, lineWidth: 1))
                }
                .buttonStyle(.plain)
                .contentShape(Rectangle())
                .accessibilityHint(
                    "Opens the reviewed draft pull request")
            } else if let recovery {
                ActionButton(title: recovery.title, verb: .commit, busy: busy) {
                    run(recovery.command)
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .confirmationDialog(
            "Cancel the running mission?",
            isPresented: $confirmCancel,
            titleVisibility: .visible
        ) {
            Button("Cancel Run", role: .destructive) { run(.cancel) }
            Button("Keep Running", role: .cancel) {}
        }
    }

    private func evidencePresentation(
        _ evidence: EvidenceSummary
    ) -> (systemImage: String, label: String, color: Color) {
        switch evidence.verificationState {
        case .skipped:
            return ("circle.dashed", "Skipped", DS.inkDim)
        case .passed:
            return ("checkmark.circle.fill", "Passed", DS.green)
        case .failed:
            return ("xmark.octagon.fill", "Failed", DS.red)
        case .unknown:
            return ("questionmark.circle", "Unknown", DS.inkDim)
        }
    }

    private func waitingDecision(_ m: MissionDetail) -> Decision? {
        guard m.state == "WAITING" else { return nil }
        return store.decisions.first { $0.missionId == m.missionId }
    }

    private func draftURL(_ m: MissionDetail) -> URL? {
        guard m.renderedState == "DRAFT_READY",
              let raw = m.pullRequestUrl,
              let url = URL(string: raw),
              ["http", "https"].contains(url.scheme?.lowercased() ?? "")
        else { return nil }
        return url
    }

    private func recoveryAction(
        _ m: MissionDetail
    ) -> (title: String, command: AppStore.MissionCommand)? {
        switch m.recoveryHint?.recommendedAction {
        case "retry_run":
            return ("Retry Run", .retryRun)
        case "retry_pipeline":
            return ("Resume Pipeline", .retryPipeline)
        case "retry_delivery":
            return ("Retry Delivery", .retryDelivery)
        default:
            return nil
        }
    }

    private func approve(override: Bool = false) {
        infoLine = nil
        failure = nil
        Task {
            handle(await store.approveMission(missionID, overridePreflight: override,
                                               preflightOverrideReason: override ? overrideReason : nil))
        }
    }

    private func run(_ command: AppStore.MissionCommand) {
        infoLine = nil
        failure = nil
        Task {
            handle(await store.missionCommand(missionID, command))
        }
    }

    private func handle(_ outcome: AppStore.ActionOutcome) {
        switch outcome {
        case .ok:
            infoLine = "Action accepted. Mission state refreshed."
            overrideDetail = nil
            overrideReason = ""
        case .info(let message):
            infoLine = message
        case .needsOverride(let detail):
            overrideDetail = detail
        case .failed(let message):
            failure = message
        }
    }

    // MARK: Run log (Direction B command log)

    @ViewBuilder
    private func logSection(_ m: MissionDetail) -> some View {
        let lines = store.streams[m.missionId] ?? []
        let events = m.events?.elements ?? []
        if !lines.isEmpty {
            // Lines arrive with the server's humanized glyphs; keep ink.
            VStack(alignment: .leading, spacing: 0) {
                ForEach(Array(lines.enumerated()), id: \.offset) { _, line in
                    Text(line)
                        .font(grid.body)
                        .foregroundStyle(DS.ink)
                        .lineSpacing(grid.bodyLineSpacing)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
            }
            .gridPad(cols: 2, rows: 0.5)
            .id(logBlockID)
        } else if !events.isEmpty {
            VStack(alignment: .leading, spacing: 0) {
                ForEach(Array(events.enumerated()), id: \.offset) { _, event in
                    eventRow(event)
                }
            }
            .gridPad(cols: 2, rows: 0.5)
        } else {
            EmptyStateRow(text: "No run yet.")
        }
    }

    /// Timeline row: a compact rail at standard sizes, then full-width
    /// metadata and summary when Dynamic Type needs the horizontal room.
    @ViewBuilder
    private func eventRow(_ event: JSONValue) -> some View {
        if typeSize.isAccessibilitySize {
            VStack(alignment: .leading, spacing: grid.row / 4) {
                eventTime(event)
                eventKind(event)
                eventSummary(event)
            }
            .padding(.vertical, grid.row / 4)
        } else {
            HStack(alignment: .firstTextBaseline, spacing: grid.cell) {
                eventTime(event)
                    .frame(width: 5 * grid.cell, alignment: .leading)
                eventKind(event)
                    .lineLimit(1)
                    .frame(width: 12 * grid.cell, alignment: .leading)
                eventSummary(event)
            }
        }
    }

    private func eventTime(_ event: JSONValue) -> some View {
        Text(clock(event["at"]?.string))
            .font(grid.dense)
            .foregroundStyle(DS.inkDim)
            .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func eventKind(_ event: JSONValue) -> some View {
        Text(event["kind"]?.string ?? "event")
            .font(grid.dense)
            .foregroundStyle(DS.inkDim)
            .fixedSize(horizontal: false, vertical: true)
            .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func eventSummary(_ event: JSONValue) -> some View {
        Text(eventBody(event))
            .font(grid.body)
            .foregroundStyle(DS.ink)
            .lineSpacing(grid.bodyLineSpacing)
            .fixedSize(horizontal: false, vertical: true)
            .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func eventBody(_ event: JSONValue) -> String {
        let raw = event["summary"]?.string
            ?? event["message"]?.string
            ?? event["detail"]?.display
            ?? "—"
        return Format.shorteningULIDs(raw)
    }

    /// UTC ISO timestamp → local wall clock "22:15" (review F5).
    private func clock(_ iso: String?) -> String {
        guard let date = Format.parseISO(iso) else { return "—" }
        return Format.timeHM(date)
    }

    // MARK: Refresh + live tick

    private func refresh() async {
        await store.refreshMission(missionID)
        await store.refreshStream(missionID: missionID)
        await refreshPayloadModel()
    }

    /// The typed MissionPayload drops `model` (its schema is pinned outside
    /// this surface), but the operator detail owes the concrete executing
    /// model, so read it from the same route's raw payload. Absent model
    /// means no row, matching the web workbench.
    private func refreshPayloadModel() async {
        guard let client = store.settings.makeClient(),
              let raw: JSONValue = try? await client.get("missions/\(missionID)")
        else { return }
        payloadModel = raw["mission"]?["model"]?.string
    }

    /// While the mission is live, poll stream + detail every 5s; the
    /// .task(id: state) restarts or cancels this when the state moves.
    private func liveTick() async {
        while !Task.isCancelled,
              Self.liveStates.contains(store.mission(missionID)?.state ?? "") {
            try? await Task.sleep(for: .seconds(5))
            if Task.isCancelled { break }
            await store.refreshStream(missionID: missionID)
            await store.refreshMission(missionID)
        }
    }
}
