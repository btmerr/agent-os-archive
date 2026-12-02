import Foundation
import SwiftUI

/// Operator-only queued Ideas. The list is primary; creation lives in a
/// standard add sheet so an empty form never displaces the backlog.
struct BacklogView: View {
    @Environment(AppStore.self) private var store
    @Environment(\.grid) private var grid
    @Environment(\.dismiss) private var dismiss
    @Environment(\.dynamicTypeSize) private var typeSize

    // Capture form
    @State private var text = ""
    @State private var repoSelection = ""
    @State private var customRepo = ""
    @State private var useCustomRepo = false
    @State private var tagsText = ""
    @State private var planningEngine = "codex"
    @State private var executionEngine = "auto"
    @State private var reviewEngine = "auto"
    @State private var formError: String?
    @State private var showCapture = {
        #if DEBUG
        return UserDefaults.standard.string(forKey: "agentos-new-idea") != nil
        #else
        return false
        #endif
    }()
    @State private var showPlanningOptions = {
        #if DEBUG
        return UserDefaults.standard.string(
            forKey: "agentos-planning-options") != nil
        #else
        return false
        #endif
    }()
    @State private var query = ""

    // Queued-list feedback
    @State private var listNote: String?
    @State private var listError: String?
    @State private var detailTarget: RawNode?
    @State private var retireTarget: RawNode?
    @State private var showRetirementConfirmation = false
    @State private var retirementReason = ""
    @State private var retirementError: String?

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
        .sheet(isPresented: $showCapture) {
            NavigationStack {
                capture
                    .navigationTitle("New Idea")
                    .navigationBarTitleDisplayMode(.inline)
                        .toolbar {
                            ToolbarItem(placement: .cancellationAction) {
                                Button("Cancel") { showCapture = false }
                            }
                            ToolbarItem(placement: .confirmationAction) {
                                Button("Add") {
                                    Task { await submit(planNow: false) }
                                }
                                .disabled(!canSubmit || ideaBusy)
                            }
                        }
            }
            .presentationBackground(DS.bg)
        }
    }

    private var content: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                queued
                Color.clear.rowFrame(1)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .background(DS.bg)
        .scrollDismissesKeyboard(.interactively)
        .refreshable { await store.refreshAll() }
        .navigationTitle("Backlog")
        .toolbar {
            if showsDismissButton {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Done") { dismiss() }
                }
            }
            ToolbarItem(placement: .topBarTrailing) {
                Button { showCapture = true } label: {
                    Image(systemName: "plus")
                }
                .accessibilityLabel("Add idea")
            }
        }
        .toolbarBackground(DS.bg, for: .navigationBar)
        .searchable(text: $query, prompt: "Search Backlog")
        .navigationDestination(
            isPresented: Binding(
                get: { detailTarget != nil },
                set: { if !$0 { detailTarget = nil } })
        ) {
            if let idea = detailTarget {
                ideaDetail(idea)
                    .navigationTitle("Idea")
                    .navigationBarTitleDisplayMode(.inline)
            }
        }
        .task(id: store.backlog.first?.id) {
            #if DEBUG
            if UserDefaults.standard.string(
                forKey: "agentos-backlog-detail") != nil,
               detailTarget == nil,
               let first = store.backlog.first {
                detailTarget = first
            }
            #endif
        }
    }

    // MARK: - Capture

    @ViewBuilder private var capture: some View {
        Form {
            Section {
                TextField(
                    "Describe what Agent OS should consider",
                    text: $text,
                    axis: .vertical)
                    .lineLimit(typeSize.isAccessibilitySize ? 3...6 : 5...10)
                    .textInputAutocapitalization(.sentences)
                    .accessibilityLabel("Idea description")
            } header: {
                Text("Idea")
            } footer: {
                Text(typeSize.isAccessibilitySize
                     ? "You can plan now or later."
                     : "Capture the outcome or problem. Planning can happen now or later.")
            }

            Section("Project") {
                LabeledContent("Repository") {
                    Menu {
                        ForEach(store.knownRepos, id: \.self) { root in
                            Button(repositoryLabel(root)) {
                                repoSelection = root
                                useCustomRepo = false
                            }
                        }
                        Button("Other…") { useCustomRepo = true }
                    } label: {
                        Text(repoLabel)
                            .foregroundStyle(repoLabelColor)
                            .lineLimit(1)
                    }
                    .accessibilityLabel("Repository")
                    .accessibilityValue(repoLabel)
                }
                if useCustomRepo {
                    TextField("Repository path", text: $customRepo)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        .keyboardType(.URL)
                }
                TextField("Tags (optional)", text: $tagsText)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
            }

            Section {
                DisclosureGroup(
                    "Planning options", isExpanded: $showPlanningOptions) {
                    enginePicker(
                        "Plan with", selection: $planningEngine,
                        options: store.engineMixOptions.planning)
                    enginePicker(
                        "Execute with", selection: $executionEngine,
                        options: ["auto"] + store.engineMixOptions.execution)
                    enginePicker(
                        "Review with", selection: $reviewEngine,
                        options: ["auto"] + store.engineMixOptions.review)
                    Button("Add and Start Planning") {
                        Task { await submit(planNow: true) }
                    }
                    .font(.body.weight(.semibold))
                    .disabled(!canSubmit || ideaBusy)
                }
            } footer: {
                Text("Optional engine choices for starting planning immediately.")
            }

            if let formError {
                Section { ErrorBanner(message: formError) }
            }
        }
        .formStyle(.grouped)
        .scrollDismissesKeyboard(.interactively)
        .onAppear { adoptDefaultRepo() }
        .onChange(of: store.knownRepos.first) { _, _ in adoptDefaultRepo() }
        .onChange(of: store.selectedRepositoryRoot) { _, _ in
            adoptFocusedRepo()
        }
    }

    private func enginePicker(
        _ label: String, selection: Binding<String>, options: [String]
    ) -> some View {
        Picker(label, selection: selection) {
            ForEach(options, id: \.self) { option in
                Text(option).tag(option)
            }
        }
        .pickerStyle(.menu)
        .accessibilityLabel("\(label) engine")
    }

    // MARK: - Queued list

    @ViewBuilder private var queued: some View {
        if let listNote {
            Group {
                if typeSize.isAccessibilitySize {
                    VStack(alignment: .leading, spacing: grid.row / 2) {
                        receiptLabel(listNote)
                        dismissReceiptButton
                    }
                } else {
                    HStack(spacing: grid.cell) {
                        receiptLabel(listNote)
                        Spacer(minLength: grid.cell)
                        dismissReceiptButton
                    }
                }
            }
                .gridPad(cols: 2, rows: 0.5)
        }
        if let listError {
            ErrorBanner(message: listError)
                .gridPad(cols: 2, rows: 0.25)
        }

        if !store.hasLoadedBacklog {
            HStack(spacing: grid.cell) {
                ProgressView()
                Text("Loading Backlog…")
                    .foregroundStyle(DS.inkDim)
            }
            .frame(maxWidth: .infinity, minHeight: 18 * grid.row)
        } else if store.backlog.isEmpty, let error = store.backlogError {
            ContentUnavailableView {
                Label("Backlog unavailable", systemImage: "exclamationmark.triangle")
            } description: {
                Text(error.message)
            } actions: {
                Button("Try Again") { Task { await store.refreshAll() } }
                    .buttonStyle(.borderedProminent)
                    .disabled(store.isRefreshing)
            }
            .frame(maxWidth: .infinity, minHeight: 18 * grid.row)
        } else {
            if let error = store.backlogError {
                VStack(alignment: .leading, spacing: grid.row / 2) {
                    ErrorBanner(message: error.message)
                    ActionButton(title: "Try Again", busy: store.isRefreshing) {
                        Task { await store.refreshAll() }
                    }
                }
                .gridPad(cols: 2, rows: 0.25)
            }
            backlogContent
        }
    }

    @ViewBuilder private var backlogContent: some View {
        if filteredBacklog.isEmpty {
            if query.isEmpty {
                ContentUnavailableView {
                    Label("No ideas yet", systemImage: "lightbulb")
                } description: {
                    Text("Capture an idea now and decide when to plan it.")
                } actions: {
                    Button("Add Idea") { showCapture = true }
                        .buttonStyle(.borderedProminent)
                }
                .frame(maxWidth: .infinity, minHeight: 18 * grid.row)
            } else {
                ContentUnavailableView.search(text: query)
                    .frame(maxWidth: .infinity, minHeight: 18 * grid.row)
            }
        } else {
            ForEach(Array(filteredBacklog.enumerated()), id: \.element.id) { index, idea in
                if index > 0 { HairlineDivider() }
                backlogRow(idea)
            }
        }
    }

    private var filteredBacklog: [RawNode] {
        let needle = query.trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
        guard !needle.isEmpty else { return store.backlog }
        return store.backlog.filter { idea in
            [idea.text, idea.repositoryRoot, idea.tags.joined(separator: " ")]
                .compactMap { $0 }.joined(separator: " ").lowercased()
                .contains(needle)
        }
    }

    private func backlogRow(_ idea: RawNode) -> some View {
        Button {
            listError = nil
            detailTarget = idea
        } label: {
            HStack(alignment: .center, spacing: grid.cell) {
                VStack(alignment: .leading, spacing: grid.row / 2) {
                    Text(idea.text ?? idea.id)
                        .font(.body)
                        .foregroundStyle(DS.ink)
                        .lineLimit(typeSize.isAccessibilitySize ? nil : 2)
                        .lineSpacing(2)
                        .frame(maxWidth: .infinity, alignment: .leading)
                    Text(meta(idea))
                        .font(DSType.caption.font)
                        .foregroundStyle(DS.inkDim)
                        .lineLimit(typeSize.isAccessibilitySize ? nil : 1)
                }
                Image(systemName: "chevron.right")
                    .font(.footnote.weight(.semibold))
                    .foregroundStyle(DS.inkDim)
                    .dynamicTypeSize(...DynamicTypeSize.accessibility1)
                    .accessibilityHidden(true)
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .frame(maxWidth: .infinity, alignment: .leading)
        .accessibilityHint("Opens the complete idea and planning action")
        .gridPad(cols: 2, rows: 0.5)
    }

    private func ideaDetail(_ idea: RawNode) -> some View {
        List {
            Section {
                Text(idea.text ?? idea.id)
                    .font(.body)
                    .textSelection(.enabled)
            }
            Section("Project") {
                if let root = idea.repositoryRoot, !root.isEmpty {
                    LabeledContent("Repository", value: Format.repoName(root))
                }
                if !idea.tags.isEmpty {
                    LabeledContent("Tags", value: idea.tags.joined(separator: ", "))
                }
                if let date = Format.dateTime(idea.createdAt) {
                    LabeledContent("Added", value: date)
                }
            }
            Section {
                Button {
                    Task {
                        if await plan(idea) { detailTarget = nil }
                    }
                } label: {
                    if store.pending.contains(idea.id) {
                        Label("Starting Planning…", systemImage: "hourglass")
                    } else {
                        Label("Plan Idea", systemImage: "sparkles")
                    }
                }
                .font(.body.weight(.semibold))
                .disabled(store.pending.contains(idea.id))
            } footer: {
                Text("Creates a planning job from this exact Backlog Idea.")
            }
            if let listError {
                Section { ErrorBanner(message: listError) }
            }
        }
        .listStyle(.insetGrouped)
        .toolbar {
            ToolbarItem(placement: .topBarTrailing) {
                Menu {
                    Button("Remove from Backlog", systemImage: "archivebox",
                           role: .destructive) {
                        retirementReason = ""
                        retirementError = nil
                        retireTarget = idea
                        showRetirementConfirmation = true
                    }
                } label: {
                    Image(systemName: "ellipsis.circle")
                }
                .accessibilityLabel("More actions for this idea")
            }
        }
        .alert(
            "Remove from Backlog?",
            isPresented: $showRetirementConfirmation
        ) {
            TextField("Reason", text: $retirementReason)
            Button("Cancel", role: .cancel) {
                retireTarget = nil
                showRetirementConfirmation = false
                retirementReason = ""
                retirementError = nil
            }
            Button("Remove", role: .destructive) {
                Task { await retireSelectedIdea() }
            }
            .disabled(retirementReason.trimmingCharacters(
                in: .whitespacesAndNewlines).isEmpty)
        } message: {
            Text(retirementError
                 ?? "The idea leaves the active Backlog and remains in history.")
        }
    }

    private func meta(_ idea: RawNode) -> String {
        var parts: [String] = []
        if let root = idea.repositoryRoot, !root.isEmpty {
            parts.append(Format.repoName(root))
        }
        if let relative = Format.relative(idea.createdAt) {
            parts.append(relative)
        }
        return parts.joined(separator: " · ")
    }

    // MARK: - Derived form state

    private var trimmedText: String {
        text.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private var effectiveRepo: String {
        (useCustomRepo ? customRepo : repoSelection)
            .trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private var parsedTags: [String] {
        tagsText.split(separator: ",")
            .map { $0.trimmingCharacters(in: .whitespaces) }
            .filter { !$0.isEmpty }
    }

    private var canSubmit: Bool { !trimmedText.isEmpty && !effectiveRepo.isEmpty }
    private var ideaBusy: Bool { store.pending.contains("new-idea") }

    private var repoLabel: String {
        if useCustomRepo { return "other…" }
        if repoSelection.isEmpty { return "choose repo" }
        return repositoryLabel(repoSelection)
    }

    private var repoLabelColor: Color {
        useCustomRepo || !repoSelection.isEmpty ? DS.ink : DS.inkDim
    }

    private func repositoryLabel(_ root: String) -> String {
        let canonical = store.repositories.first {
            $0["root"]?.string == root
        }?["slug"]?.string
        if let canonical, !canonical.isEmpty { return canonical }
        return Format.repoName(root)
    }

    private func adoptDefaultRepo() {
        guard repoSelection.isEmpty, !useCustomRepo else { return }
        if !store.selectedRepositoryRoot.isEmpty {
            repoSelection = store.selectedRepositoryRoot
        } else if let first = store.knownRepos.first {
            repoSelection = first
        }
    }

    private func adoptFocusedRepo() {
        guard !useCustomRepo, !store.selectedRepositoryRoot.isEmpty else {
            return
        }
        repoSelection = store.selectedRepositoryRoot
    }

    // MARK: - Actions

    private func submit(planNow: Bool) async {
        formError = nil
        let outcome = planNow
            ? await store.submitIdea(text: trimmedText, repo: effectiveRepo,
                                     engine: planningEngine, role: nil,
                                     executionEngine: executionEngine,
                                     reviewEngine: reviewEngine)
            : await store.queueIdea(text: trimmedText, repo: effectiveRepo,
                                    tags: parsedTags)
        switch outcome {
        case .ok:
            text = ""
            tagsText = ""
            showCapture = false
            showListNote(planNow ? "Planning started." : "Idea queued.")
        case .info(let message):
            showCapture = false
            showListNote(message)
        case .needsOverride(let message), .failed(let message):
            formError = message
        }
    }

    private func plan(_ idea: RawNode) async -> Bool {
        listError = nil
        switch await store.planIdea(idea.id, engine: planningEngine, role: nil,
                                    executionEngine: executionEngine,
                                    reviewEngine: reviewEngine) {
        case .ok:
            showListNote("Planning started.")
            return true
        case .info(let message):
            showListNote(message)
            return true
        case .needsOverride(let message), .failed(let message):
            listError = message
            return false
        }
    }

    private func retireSelectedIdea() async {
        guard let idea = retireTarget else { return }
        let reason = retirementReason.trimmingCharacters(
            in: .whitespacesAndNewlines)
        guard !reason.isEmpty else { return }
        showRetirementConfirmation = false
        retireTarget = nil
        listError = nil
        retirementError = nil
        switch await store.retireIdea(idea.id, reason: reason) {
        case .ok:
            retirementReason = ""
            detailTarget = nil
            showListNote("Idea removed from Backlog.")
        case .info(let message):
            retirementReason = ""
            detailTarget = nil
            showListNote(message)
        case .needsOverride(let message), .failed(let message):
            listError = message
            retirementError = message
            retireTarget = idea
            showRetirementConfirmation = true
        }
    }

    private func showListNote(_ message: String) {
        listNote = message
    }

    private func receiptLabel(_ message: String) -> some View {
        Label(message, systemImage: "checkmark.circle.fill")
            .font(grid.body)
            .foregroundStyle(DS.green)
            .fixedSize(horizontal: false, vertical: true)
    }

    private var dismissReceiptButton: some View {
        Button("Dismiss") { listNote = nil }
            .font(grid.body.weight(.semibold))
            .buttonStyle(.bordered)
            .tint(DS.ink)
            .frame(minHeight: 44)
    }
}
