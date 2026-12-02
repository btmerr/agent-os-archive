import Foundation
import SwiftUI

/// Two isolated Brain roles share one destination: Assistant is a read-only
/// conversation; Operator owns one explicit assignment and its Builds.
struct BrainView: View {
    private enum Role: String, CaseIterable, Identifiable {
        case assistant = "Assistant"
        case `operator` = "Operator"

        var id: String { rawValue }
    }

    @Environment(AppStore.self) private var store
    @Environment(\.grid) private var grid
    @Environment(\.dismiss) private var dismiss
    @Environment(\.dynamicTypeSize) private var typeSize

    @SceneStorage("agentos.brainAssistantDraft") private var assistantDraft = ""
    @SceneStorage("agentos.brainOperatorDraft") private var operatorDraft = ""
    @State private var selectedRole: Role = .assistant
    @State private var operatorMode = "follow_up"
    @State private var branchOrigin: BrainEntry?
    @State private var assistantReceipt: String?
    @State private var operatorReceipt: String?
    @State private var assistantReceiptIsError = false
    @State private var operatorReceiptIsError = false
    @State private var refreshing = true
    @State private var showGoalEditor = false
    @State private var goalDraft = ""
    @State private var showAccessibleComposer = false
    @FocusState private var composerFocused: Bool

    private let showsDismissButton: Bool
    private let reviewDecision: ((String) -> Void)?

    init(
        showsDismissButton: Bool = true,
        reviewDecision: ((String) -> Void)? = nil
    ) {
        self.showsDismissButton = showsDismissButton
        self.reviewDecision = reviewDecision
    }

    private var enabled: Bool {
        store.brainStatus?["enabled"]?.boolValue == true
    }

    private var assistantEntries: [BrainEntry] {
        store.brainThread?.assistant.entries ?? []
    }

    private var operatorEntries: [BrainEntry] {
        store.brainThread?.operator.entries ?? []
    }

    private var operatorStatus: JSONValue? {
        store.brainStatus?["roles"]?["operator"]
    }

    private var assistantStatus: JSONValue? {
        store.brainStatus?["roles"]?["assistant"]
    }

    private var operatorDashboard: JSONValue? {
        operatorStatus?["dashboard"]
    }

    private var operatorNow: JSONValue? {
        operatorDashboard?["now"]
    }

    private var goal: BrainGoal? {
        store.brainThread?.operator.goal
    }

    private var operatorHasActiveGoal: Bool {
        goal?.status?.lowercased() == "active"
    }

    var body: some View {
        VStack(spacing: 0) {
            Picker("Brain role", selection: $selectedRole) {
                ForEach(Role.allCases) { role in
                    Text(role.rawValue).tag(role)
                }
            }
            .pickerStyle(.segmented)
            .padding(.horizontal, 16)
            .padding(.vertical, 8)
            .accessibilityHint(
                "Assistant answers questions. Operator manages its assigned work.")
            .onChange(of: selectedRole) { _, role in
                if role == .assistant { branchOrigin = nil }
            }

            Group {
                switch selectedRole {
                case .assistant: assistantList
                case .operator: operatorList
                }
            }
        }
        .background(DS.bg)
        .navigationTitle("Brain")
        .navigationBarTitleDisplayMode(.inline)
        .toolbarBackground(DS.bg, for: .navigationBar)
        .toolbar {
            if showsDismissButton {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Done") { dismiss() }
                }
            }
            if enabled, typeSize.isAccessibilitySize {
                ToolbarItem(placement: .primaryAction) {
                    Button {
                        showAccessibleComposer = true
                    } label: {
                        Image(systemName: "square.and.pencil")
                            .frame(width: 44, height: 44)
                    }
                    .accessibilityLabel(composerTitle)
                    .accessibilityHint("Opens a full-screen message editor.")
                }
            }
        }
        .safeAreaInset(edge: .bottom, spacing: 0) {
            if enabled, !typeSize.isAccessibilitySize { composer }
        }
        .sheet(isPresented: $showGoalEditor) { goalEditor }
        .sheet(isPresented: $showAccessibleComposer) { accessibleComposer }
        .task { await refresh() }
    }

    private var assistantList: some View {
        ScrollViewReader { proxy in
            List {
            Section {
                operatorStrip
                    .listRowInsets(
                        EdgeInsets(top: 8, leading: 16, bottom: 8, trailing: 16))
                    .listRowBackground(Color.clear)
                    .listRowSeparator(.hidden)
                if let error = store.brainError {
                    ErrorBanner(message: error.message)
                }
            }

            Section("Conversation") {
                if refreshing, store.brainThread == nil {
                    HStack(spacing: grid.cell) {
                        ProgressView()
                        Text("Loading Assistant…")
                            .foregroundStyle(DS.inkDim)
                    }
                } else if assistantEntries.isEmpty {
                    ContentUnavailableView(
                        "Ask Assistant",
                        systemImage: "bubble.left.and.bubble.right",
                        description: Text(
                            enabled
                                ? "Ask what Agent OS is doing, why it made a decision, or what needs you."
                                : store.brainReachability.isCurrent
                                    ? "Brain is off. Enable it in Settings to start a new conversation."
                                    : "Brain status couldn’t be read. Pull to refresh; if that fails, check the server address and token in Settings."))
                } else {
                    ForEach(Array(assistantEntries.enumerated()), id: \.element.id) {
                        index, entry in
                        BrainTurnRow(
                            entry: entry,
                            showsSpeaker: showSpeaker(in: assistantEntries, at: index),
                            onReviewDecision: {},
                            onChangeApproach: nil)
                            .id(entry.id)
                            .listRowInsets(
                                EdgeInsets(top: 4, leading: 16,
                                           bottom: 4, trailing: 16))
                            .listRowBackground(Color.clear)
                            .listRowSeparator(.hidden)
                    }
                }
            }

            previousHistory
            }
            .listStyle(.insetGrouped)
            .scrollContentBackground(.hidden)
            .refreshable { await refresh() }
            .onChange(of: assistantEntries.last?.id) { _, turnID in
                if let turnID { proxy.scrollTo(turnID, anchor: .bottom) }
            }
        }
    }

    private var operatorList: some View {
        ScrollViewReader { proxy in
            List {
            Section("Current assignment") {
                assignmentCard
                    .listRowInsets(
                        EdgeInsets(top: 8, leading: 16, bottom: 8, trailing: 16))
                    .listRowBackground(Color.clear)
                    .listRowSeparator(.hidden)
            }

            if let decision = openAuthorization {
                Section("Needs you") {
                    Button {
                        openDecision(decision.id)
                    } label: {
                        VStack(alignment: .leading, spacing: 6) {
                            Text(decision.summary ?? "Review Operator request")
                                .font(.body.weight(.semibold))
                                .foregroundStyle(DS.ink)
                            Text(decision.reason ?? decision.text)
                                .font(DSType.caption.font)
                                .foregroundStyle(DS.inkDim)
                            Text("Review approval")
                                .font(.body.weight(.semibold))
                                .foregroundStyle(DS.amber)
                                .frame(maxWidth: .infinity, minHeight: 44)
                                .background(
                                    DS.amber.opacity(0.12),
                                    in: RoundedRectangle(cornerRadius: 11))
                        }
                    }
                    .buttonStyle(.plain)
                }
            }

            Section("Activity") {
                if refreshing, store.brainThread == nil {
                    HStack(spacing: grid.cell) {
                        ProgressView()
                        Text("Loading Operator…")
                            .foregroundStyle(DS.inkDim)
                    }
                } else if operatorEntries.isEmpty {
                    Text(enabled
                         ? "No current Operator activity. Set one explicit assignment."
                         : "Brain is off. Current and previous activity remain read-only.")
                        .foregroundStyle(DS.inkDim)
                } else {
                    ForEach(Array(operatorEntries.enumerated()), id: \.element.id) {
                        index, entry in
                        BrainTurnRow(
                            entry: entry,
                            showsSpeaker: showSpeaker(in: operatorEntries, at: index),
                            onReviewDecision: { openDecision(entry.id) },
                            onChangeApproach: canBranch(entry) ? {
                                branchOrigin = entry
                                operatorMode = "steer"
                                composerFocused = true
                            } : nil)
                            .id(entry.id)
                            .listRowInsets(
                                EdgeInsets(top: 4, leading: 16,
                                           bottom: 4, trailing: 16))
                            .listRowBackground(Color.clear)
                            .listRowSeparator(.hidden)
                    }
                }
            }

            previousHistory
            }
            .listStyle(.insetGrouped)
            .scrollContentBackground(.hidden)
            .refreshable { await refresh() }
            .onChange(of: operatorEntries.last?.id) { _, turnID in
                if let turnID { proxy.scrollTo(turnID, anchor: .bottom) }
            }
        }
    }

    private var operatorStrip: some View {
        Button {
            selectedRole = .operator
        } label: {
            HStack(spacing: 10) {
                Circle()
                    .fill(operatorToneColor)
                    .frame(width: 9, height: 9)
                VStack(alignment: .leading, spacing: 2) {
                    Text(operatorNow?["label"]?.string.map {
                        "Operator \($0.lowercased())"
                    } ?? "Operator unavailable")
                        .font(.caption.weight(.semibold))
                    Text(operatorNow?["headline"]?.string
                         ?? "No active assignment")
                        .font(DSType.caption.font)
                        .foregroundStyle(DS.inkDim)
                        .lineLimit(2)
                }
                Spacer()
                if operatorNow?["requires_action"]?.boolValue == true {
                    Text("Needs you")
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(DS.amber)
                }
                Image(systemName: "chevron.right")
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(DS.inkDim)
            }
            .padding(14)
            .frame(maxWidth: .infinity, minHeight: 52, alignment: .leading)
            .background(DS.surface, in: RoundedRectangle(cornerRadius: 14))
            .overlay {
                RoundedRectangle(cornerRadius: 14)
                    .strokeBorder(DS.line, lineWidth: 1)
            }
        }
        .buttonStyle(.plain)
        .accessibilityLabel("Open Operator status")
    }

    private var assignmentCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Label(
                    operatorNow?["label"]?.string ?? "Unavailable",
                    systemImage: operatorSymbol)
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(operatorToneColor)
                Spacer()
                if let updated = operatorNow?["updated_at"]?.string {
                    Text(relativeDate(updated))
                        .font(DSType.caption.font)
                        .foregroundStyle(DS.inkDim)
                }
            }
            Text(goal?.statement
                 ?? operatorNow?["headline"]?.string
                 ?? "Set one explicit Operator assignment")
                .font(.title3.weight(.semibold))
                .foregroundStyle(DS.ink)
                .fixedSize(horizontal: false, vertical: true)
            Text(operatorNow?["summary"]?.string
                 ?? "The Operator will see only Work and Builds bound to this assignment.")
                .font(DSType.narrative.font)
                .foregroundStyle(DS.inkDim)
                .lineSpacing(grid.bodyLineSpacing)
                .fixedSize(horizontal: false, vertical: true)
            if let target = operatorNow?["target"],
               target["kind"]?.string == "build",
               let id = target["id"]?.string {
                Button {
                    store.arrival = .mission(id)
                    dismiss()
                } label: {
                    Label(target["label"]?.string ?? "Open Build",
                          systemImage: "hammer")
                        .frame(minHeight: 44)
                }
                .buttonStyle(.plain)
                .foregroundStyle(DS.green)
            }
            HStack(spacing: grid.cell) {
                Button(goal == nil ? "Set assignment" : "Change assignment") {
                    goalDraft = goal?.statement ?? ""
                    showGoalEditor = true
                }
                .buttonStyle(.bordered)
                if let goal {
                    if goal.status?.lowercased() == "active" {
                        Button("Pause") { Task { await updateGoal("pause") } }
                            .buttonStyle(.bordered)
                    } else if goal.status?.lowercased() == "paused" {
                        Button("Resume") { Task { await updateGoal("resume") } }
                            .buttonStyle(.borderedProminent)
                            .tint(DS.green)
                    }
                    if goal.status?.lowercased() != "completed" {
                        Menu {
                            Button("Complete assignment",
                                   systemImage: "checkmark.circle") {
                                Task { await updateGoal("complete") }
                            }
                        } label: {
                            Image(systemName: "ellipsis.circle")
                                .frame(width: 44, height: 44)
                        }
                        .accessibilityLabel("Assignment actions")
                    }
                }
            }
        }
        .padding(16)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(DS.surface, in: RoundedRectangle(cornerRadius: 16))
        .overlay {
            RoundedRectangle(cornerRadius: 16)
                .strokeBorder(operatorToneColor.opacity(0.32), lineWidth: 1)
        }
    }

    @ViewBuilder private var previousHistory: some View {
        if let history = store.brainThread?.previous, history.count > 0 {
            Section {
                DisclosureGroup("Previous Brain history (\(history.count))") {
                    Text("Read-only activity from before Assistant and Operator were separated.")
                        .font(DSType.caption.font)
                        .foregroundStyle(DS.inkDim)
                    ForEach(history.entries.suffix(30)) { entry in
                        VStack(alignment: .leading, spacing: 3) {
                            Text(entry.summary ?? entry.text)
                                .font(DSType.caption.font)
                                .foregroundStyle(DS.ink)
                            if let state = entry.stateLabel {
                                Text(state)
                                    .font(DSType.caption.font)
                                    .foregroundStyle(DS.inkDim)
                            }
                        }
                        .padding(.vertical, 4)
                    }
                }
            }
        }
    }

    private var composer: some View {
        VStack(alignment: .leading, spacing: 6) {
            if selectedRole == .operator {
                Picker("Operator delivery", selection: $operatorMode) {
                    Text("Follow up").tag("follow_up")
                    Text("Change approach").tag("steer")
                }
                .pickerStyle(.segmented)
                if let branchOrigin {
                    Text("Starting from: \(branchOrigin.summary ?? branchOrigin.text)")
                        .font(DSType.caption.font)
                        .foregroundStyle(DS.inkDim)
                        .lineLimit(2)
                }
            }
            HStack(alignment: .bottom, spacing: grid.cell) {
                TextField(composerPlaceholder, text: activeDraft, axis: .vertical)
                    .lineLimit(1...5)
                    .padding(.horizontal, 14)
                    .padding(.vertical, 11)
                    .background(DS.surface, in: RoundedRectangle(cornerRadius: 20))
                    .overlay {
                        RoundedRectangle(cornerRadius: 20)
                            .strokeBorder(DS.line, lineWidth: 1)
                    }
                    .focused($composerFocused)
                    .accessibilityLabel(composerTitle)
                    .disabled(
                        roleIsPending
                            || (selectedRole == .operator
                                && !operatorHasActiveGoal))
                Button {
                    Task { await send() }
                } label: {
                    if roleIsPending {
                        ProgressView().frame(width: 44, height: 44)
                    } else {
                        Image(systemName: "arrow.up.circle.fill")
                            .font(.system(size: 34, weight: .semibold))
                            .frame(width: 44, height: 44)
                    }
                }
                .accessibilityLabel("Send to \(selectedRole.rawValue)")
                .disabled(!canSend)
                .opacity(canSend ? 1 : 0.5)
            }
            if let receipt {
                Text(receipt)
                    .font(DSType.caption.font)
                    .foregroundStyle(receiptIsError ? DS.red : DS.inkDim)
            }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 10)
        .background(DS.bg)
        .overlay(alignment: .top) { HairlineDivider() }
    }

    private var accessibleComposer: some View {
        NavigationStack {
            Form {
                Section(composerTitle) {
                    TextField(composerPlaceholder, text: activeDraft, axis: .vertical)
                        .lineLimit(6...12)
                        .focused($composerFocused)
                        .disabled(
                            roleIsPending
                                || (selectedRole == .operator
                                    && !operatorHasActiveGoal))
                }
                if selectedRole == .operator {
                    Section("Delivery") {
                        Picker("Operator delivery", selection: $operatorMode) {
                            Text("Follow up").tag("follow_up")
                            Text("Change approach").tag("steer")
                        }
                    }
                }
            }
            .navigationTitle(composerTitle)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { showAccessibleComposer = false }
                        .disabled(roleIsPending)
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Send") { Task { await sendAccessible() } }
                        .disabled(!canSend)
                }
            }
            .task { composerFocused = true }
        }
        .presentationBackground(DS.bg)
    }

    private var goalEditor: some View {
        NavigationStack {
            Form {
                Section {
                    TextField(
                        "Name the outcome and the Work or Build it owns",
                        text: $goalDraft, axis: .vertical)
                        .lineLimit(4...10)
                } header: {
                    Text("Operator assignment")
                } footer: {
                    Text("IDs named here bind existing Work or Builds. Otherwise the Operator may propose new Work, but it cannot adopt unrelated missions.")
                }
            }
            .navigationTitle(goal == nil ? "Set Assignment" : "Change Assignment")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { showGoalEditor = false }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Save") { Task { await saveGoal() } }
                        .disabled(goalDraft.trimmingCharacters(
                            in: .whitespacesAndNewlines).isEmpty)
                }
            }
        }
        .presentationBackground(DS.bg)
    }

    private var activeDraft: Binding<String> {
        selectedRole == .assistant ? $assistantDraft : $operatorDraft
    }

    private var receipt: String? {
        selectedRole == .assistant ? assistantReceipt : operatorReceipt
    }

    private var receiptIsError: Bool {
        selectedRole == .assistant
            ? assistantReceiptIsError : operatorReceiptIsError
    }

    private func setReceipt(
        _ message: String?, error: Bool = false, for role: Role
    ) {
        switch role {
        case .assistant:
            assistantReceipt = message
            assistantReceiptIsError = error
        case .operator:
            operatorReceipt = message
            operatorReceiptIsError = error
        }
    }

    private var roleIsPending: Bool {
        store.pending.contains(
            selectedRole == .assistant
                ? "brain-assistant-message" : "brain-operator-message")
    }

    private var canSend: Bool {
        enabled
            && (selectedRole == .assistant || operatorHasActiveGoal)
            && !activeDraft.wrappedValue.trimmingCharacters(
                in: .whitespacesAndNewlines).isEmpty
            && !roleIsPending
    }

    private var composerTitle: String {
        selectedRole == .assistant ? "Ask Assistant" : "Message Operator"
    }

    private var composerPlaceholder: String {
        selectedRole == .assistant
            ? "Ask Assistant"
            : (!operatorHasActiveGoal
               ? "Set an active assignment first"
               : operatorMode == "steer"
               ? "Change the approach after the current Build"
               : "Follow up with Operator")
    }

    private var openAuthorization: BrainEntry? {
        operatorEntries.last(where: {
            $0.kind == "authorization" && $0.answered == false
        })
    }

    private var operatorToneColor: Color {
        switch operatorNow?["tone"]?.string {
        case "attention": DS.amber
        case "danger": DS.red
        case "progress", "positive": DS.green
        default: DS.inkDim
        }
    }

    private var operatorSymbol: String {
        switch operatorNow?["state"]?.string {
        case "working", "sensing": "arrow.triangle.2.circlepath"
        case "needs_you": "exclamationmark.circle.fill"
        case "problem", "unavailable": "exclamationmark.triangle.fill"
        case "completed", "caught_up": "checkmark.circle.fill"
        case "paused", "off": "pause.circle.fill"
        default: "circle"
        }
    }

    private func showSpeaker(in entries: [BrainEntry], at index: Int) -> Bool {
        guard index > 0 else { return true }
        let entry = entries[index]
        let previous = entries[index - 1]
        return entry.isOwner != previous.isOwner
            || entry.kind == "authorization"
            || entry.status == "failure"
    }

    private func canBranch(_ entry: BrainEntry) -> Bool {
        operatorHasActiveGoal
            && entry.agentRole == "operator"
            && ["intent", "follow_up", "steer", "decision",
                "authorization"].contains(entry.kind ?? "")
    }

    private func openDecision(_ id: String) {
        if let reviewDecision {
            reviewDecision(id)
        } else {
            store.arrival = .decision(id)
            dismiss()
        }
    }

    private func relativeDate(_ timestamp: String) -> String {
        let formatter = ISO8601DateFormatter()
        guard let date = formatter.date(from: timestamp) else { return "Updated" }
        let relative = RelativeDateTimeFormatter()
        relative.unitsStyle = .abbreviated
        return relative.localizedString(for: date, relativeTo: Date())
    }

    private func send() async {
        let sentRole = selectedRole
        let sentDraft = activeDraft
        let sentMode = sentRole == .assistant ? "message" : operatorMode
        let sentParentTurnID = (
            sentRole == .operator && sentMode == "steer"
                ? branchOrigin?.id : nil)
        let draft = sentDraft.wrappedValue
            .trimmingCharacters(in: .whitespacesAndNewlines)
        guard !draft.isEmpty else { return }
        setReceipt(
            sentRole == .assistant
                ? "Assistant is thinking…" : "Sending to Operator…",
            for: sentRole)
        let outcome = await store.sendBrainMessage(
            draft,
            mode: sentMode,
            parentTurnID: sentParentTurnID,
            agentRole: sentRole == .assistant ? "assistant" : "operator")
        switch outcome {
        case .ok:
            sentDraft.wrappedValue = ""
            if sentRole == .operator { branchOrigin = nil }
            setReceipt(
                sentRole == .assistant
                    ? "Assistant replied." : "Operator received your message.",
                for: sentRole)
        case .info(let message):
            sentDraft.wrappedValue = ""
            if sentRole == .operator { branchOrigin = nil }
            setReceipt(message, for: sentRole)
        case .needsOverride(let message), .failed(let message):
            setReceipt("Message not sent: \(message)", error: true, for: sentRole)
        }
        // A repository switch can leave the Operator without an assignment.
        // The composer is disabled then; it must not keep the keyboard.
        if sentRole == .operator, !operatorHasActiveGoal {
            composerFocused = false
        }
    }

    private func sendAccessible() async {
        await send()
        if activeDraft.wrappedValue.isEmpty, !receiptIsError {
            showAccessibleComposer = false
        }
    }

    private func saveGoal() async {
        let statement = goalDraft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !statement.isEmpty else { return }
        switch await store.sendBrainMessage(
            "/goal \(statement)", agentRole: "operator") {
        case .ok, .info(_):
            goalDraft = ""
            showGoalEditor = false
            setReceipt("Operator assignment saved.", for: .operator)
        case .needsOverride(let message), .failed(let message):
            setReceipt(
                "Assignment not changed: \(message)", error: true,
                for: .operator)
        }
    }

    private func updateGoal(_ action: String) async {
        switch await store.sendBrainMessage(
            "/\(action)", agentRole: "operator") {
        case .ok, .info(_):
            setReceipt(action == "pause" ? "Operator paused."
                : action == "resume" ? "Operator resumed."
                : "Assignment completed.", for: .operator)
        case .needsOverride(let message), .failed(let message):
            setReceipt(
                "Assignment not updated: \(message)", error: true,
                for: .operator)
        }
    }

    private func refresh() async {
        refreshing = true
        await store.refreshBrain()
        refreshing = false
    }
}

private struct BrainTurnRow: View {
    let entry: BrainEntry
    let showsSpeaker: Bool
    let onReviewDecision: () -> Void
    let onChangeApproach: (() -> Void)?

    @Environment(\.grid) private var grid

    var body: some View {
        HStack(alignment: .bottom, spacing: grid.cell) {
            if entry.isOwner { Spacer(minLength: 44) }
            VStack(alignment: .leading, spacing: 6) {
                HStack {
                    if showsSpeaker {
                        Text(speaker)
                            .font(.caption.weight(.semibold))
                            .foregroundStyle(speakerColor)
                    }
                    Spacer(minLength: 0)
                    if let onChangeApproach {
                        Menu {
                            Button("Change approach from here",
                                   systemImage: "arrow.triangle.branch",
                                   action: onChangeApproach)
                        } label: {
                            Image(systemName: "ellipsis")
                                .frame(width: 44, height: 44)
                        }
                        .accessibilityLabel("More actions for this Operator turn")
                    }
                }
                Text(primaryText)
                    .font(DSType.narrative.font)
                    .foregroundStyle(entry.status == "failure" ? DS.red : DS.ink)
                    .lineSpacing(grid.bodyLineSpacing)
                    .textSelection(.enabled)
                if let reason = entry.reason, reason != entry.summary {
                    Text(reason)
                        .font(DSType.caption.font)
                        .foregroundStyle(DS.inkDim)
                }
                if entry.processing == true {
                    Label("Thinking…", systemImage: "ellipsis.bubble")
                        .font(DSType.caption.font)
                        .foregroundStyle(DS.inkDim)
                }
                if entry.kind == "authorization", entry.answered == false {
                    Button(action: onReviewDecision) {
                        Text("Review decision")
                            .font(DSType.narrative.font.weight(.semibold))
                            .foregroundStyle(DS.amber)
                            .frame(minHeight: 44)
                    }
                }
                if showsResult, let result = entry.result {
                    Text(result)
                        .font(DSType.caption.font)
                        .foregroundStyle(DS.inkDim)
                }
                if showsStateLabel, let state = entry.stateLabel {
                    Text(state)
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(DS.inkDim)
                }
                if let detail = entry.detail, !detail.isEmpty {
                    DisclosureGroup("Full details") {
                        Text(detail)
                            .font(DSType.caption.font)
                            .foregroundStyle(DS.inkDim)
                            .textSelection(.enabled)
                    }
                }
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 12)
            .frame(maxWidth: isActionable ? .infinity : 560, alignment: .leading)
            .background(bubbleFill, in: RoundedRectangle(cornerRadius: 16))
            .overlay {
                RoundedRectangle(cornerRadius: 16)
                    .strokeBorder(bubbleBorder, lineWidth: 1)
            }
            if !entry.isOwner && !isActionable { Spacer(minLength: 28) }
        }
        .frame(maxWidth: .infinity,
               alignment: entry.isOwner ? .trailing : .leading)
        .accessibilityElement(children: .contain)
    }

    private var speaker: String {
        if entry.isOwner { return entry.kind == "intent" ? "You · Assignment" : "You" }
        return entry.agentRole == "assistant" ? "Assistant"
            : entry.kind == "authorization" ? "Operator · Needs You" : "Operator"
    }

    private var speakerColor: Color {
        isActionable ? DS.amber : entry.isOwner ? DS.ink : DS.green
    }

    private var isActionable: Bool {
        entry.kind == "authorization" && entry.answered == false
    }

    private var bubbleFill: Color {
        if isActionable { return DS.amber.opacity(0.09) }
        if entry.status == "failure" { return DS.red.opacity(0.07) }
        return entry.isOwner ? DS.ink.opacity(0.07) : DS.surface
    }

    private var bubbleBorder: Color {
        if isActionable { return DS.amber.opacity(0.35) }
        if entry.status == "failure" { return DS.red.opacity(0.22) }
        return DS.line.opacity(entry.isOwner ? 0.7 : 0.45)
    }

    private var fallbackText: String {
        entry.text.isEmpty
            ? entry.kind?.replacingOccurrences(of: "_", with: " ")
                ?? "Update recorded"
            : entry.text.replacingOccurrences(of: "\\n", with: "\n")
    }

    private var primaryText: String {
        entry.summary ?? fallbackText
    }

    private var showsResult: Bool {
        guard let result = entry.result?.trimmingCharacters(
            in: .whitespacesAndNewlines), !result.isEmpty else { return false }
        return result.caseInsensitiveCompare(primaryText) != .orderedSame
    }

    private var showsStateLabel: Bool {
        guard let state = entry.stateLabel?.trimmingCharacters(
            in: .whitespacesAndNewlines), !state.isEmpty else { return false }
        if primaryText.range(of: state, options: .caseInsensitive) != nil {
            return false
        }
        return entry.result?.range(of: state, options: .caseInsensitive) == nil
    }
}
