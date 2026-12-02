import Foundation
import SwiftUI
import UIKit
import UserNotifications

private enum BuildListScope: String, CaseIterable, Identifiable {
    case needsYou
    case all

    var id: Self { self }
    var label: String { self == .needsYou ? "Needs You" : "All Builds" }
}

nonisolated private extension APIClient {
    func createProductWork(
        text: String, repoRoot: String, idempotencyKey: String
    ) async throws -> ProductWorkDetail {
        try await post(
            "work",
            body: ProductWorkCreateBody(text: text, repoRoot: repoRoot),
            idempotencyKey: idempotencyKey)
    }

    func reviseProductCanvas(
        workID: String, baseRevisionDigest: String, canvas: ProductWorkCanvas
    ) async throws -> ProductWorkDetail {
        try await post(
            "work/\(workID)/revisions",
            body: ProductWorkRevisionBody(
                baseRevisionDigest: baseRevisionDigest,
                content: ProductWorkRevisionContent(
                    draftQuestion: nil, canvas: canvas)),
            agent: true)
    }

    func reviseProductNote(
        workID: String, baseRevisionDigest: String, draftQuestion: String
    ) async throws -> ProductWorkDetail {
        try await post(
            "work/\(workID)/revisions",
            body: ProductWorkRevisionBody(
                baseRevisionDigest: baseRevisionDigest,
                content: ProductWorkRevisionContent(
                    draftQuestion: draftQuestion, canvas: nil)),
            agent: true)
    }

    func acceptProductSuggestion(
        workID: String, suggestionID: String, baseRevisionDigest: String
    ) async throws -> ProductWorkSuggestionAcceptance {
        try await post(
            "work/\(workID)/suggestions/\(suggestionID)/accept",
            body: ProductWorkSuggestionBody(
                baseRevisionDigest: baseRevisionDigest),
            agent: true)
    }

    func undoProductSuggestion(
        workID: String, baseRevisionDigest: String
    ) async throws -> ProductWorkDetail {
        try await post(
            "work/\(workID)/undo",
            body: ProductWorkSuggestionBody(
                baseRevisionDigest: baseRevisionDigest),
            agent: true)
    }

    func handleProductWork(
        workID: String, revisionDigest: String, idempotencyKey: String
    ) async throws -> ProductWorkHandleResponse {
        try await post(
            "work/\(workID)/handle",
            body: ProductWorkHandleBody(revisionDigest: revisionDigest),
            idempotencyKey: idempotencyKey,
            agent: false)
    }
}

private enum ProductLoad<Value> {
    case loading
    case loaded(Value)
    case failed(String)
}

private func productErrorMessage(_ error: Error) -> String {
    if let apiError = error as? APIError {
        if apiError.code == "decode_error" {
            return "Agent OS returned data this version of the app couldn’t read. Update the app, then try again."
        }
        switch apiError.httpStatus {
        case 0:
            return apiError.detail
                ?? "Agent OS couldn’t be reached. Check the server address and your network."
        case 401:
            return "Your Agent OS token was rejected. Update it in Operator settings."
        case 403:
            return "This device isn’t allowed to read Agent OS. Check your connection and access."
        case 400:
            return apiError.detail ?? "Check the Work description and project, then try again."
        case 404:
            return "This item is no longer available."
        case 429:
            return "Agent OS is busy right now. Wait a moment, then try again."
        case 500...599:
            return "Agent OS couldn’t complete this request. Try again in a moment."
        default:
            return "Agent OS couldn’t load this content. Try again."
        }
    }
    if let urlError = error as? URLError {
        switch urlError.code {
        case .notConnectedToInternet:
            return "You’re offline. Reconnect, then try again."
        case .timedOut:
            return "Agent OS took too long to respond. Try again."
        case .cannotFindHost, .cannotConnectToHost, .networkConnectionLost,
             .dnsLookupFailed:
            return "Agent OS couldn’t be reached. Check the server and your network, then try again."
        case .secureConnectionFailed, .serverCertificateUntrusted:
            return "A secure connection to Agent OS couldn’t be made. Check the server certificate."
        default:
            break
        }
    }
    return "Something went wrong while loading this content. Try again."
}

private struct ProductFailureView: View {
    let title: String
    let message: String
    let retry: () async -> Void
    @State private var isRetrying = false

    var body: some View {
        ContentUnavailableView {
            Label(title, systemImage: "exclamationmark.triangle")
        } description: {
            Text(message)
        } actions: {
            Button {
                isRetrying = true
                Task {
                    await retry()
                    isRetrying = false
                }
            } label: {
                if isRetrying {
                    ProgressView()
                        .accessibilityLabel("Trying again")
                } else {
                    Label("Try Again", systemImage: "arrow.clockwise")
                }
            }
            .buttonStyle(.borderedProminent)
            .disabled(isRetrying)
        }
    }
}

struct ConsumerWorkView: View {
    @Environment(SettingsStore.self) private var settings
    @Environment(AppStore.self) private var store
    @Environment(\.horizontalSizeClass) private var horizontalSizeClass
    @State private var content: ProductLoad<[ProductWork]> = .loading
    @State private var showOperator = false
    @State private var showOperations = false
    @State private var proofWorkID: String?
    @State private var selectedWorkID: String?
    @State private var query = ""
    @State private var showCreateWork = false
    @State private var workNextCursor: String?
    @State private var isLoadingOlderWork = false
    @State private var olderWorkError: String?

    var body: some View {
        Group {
            if horizontalSizeClass == .regular {
                regularWorkspace
            } else {
                compactWorkspace
            }
        }
        .task(id: settings.connection) {
            await load()
            #if DEBUG
            if UserDefaults.standard.string(forKey: "agentos-load-older") == "work" {
                await loadOlderWork()
            }
            if let workID = UserDefaults.standard.string(forKey: "agentos-work"),
               workID != "list" {
                open(workID)
            }
            if UserDefaults.standard.string(forKey: "agentos-operator") != nil {
                showOperator = true
            }
            if UserDefaults.standard.string(forKey: "agentos-new-work") != nil {
                showCreateWork = true
            }
            if UserDefaults.standard.string(forKey: "agentos-work-attention") != nil,
               case .loaded(var items) = content, !items.isEmpty {
                // Simulator proof injection only: the fixture server has no
                // scenario for a populated "attention" contract, so the
                // proof harness attaches one to the first loaded Work row
                // exactly as the server would, matching the real payload
                // shape (agentos/work_product.py:_attention_payload).
                items[0].attention = NotificationPayload(
                    contractVersion: 2, tier: "NEEDS-YOU",
                    action: "Review the decision",
                    reason: "The reviewed change is ready for your decision.",
                    consequence:
                        "Work on the affected goal remains blocked until it is resolved.",
                    recommendation: "Review the evidence and choose.",
                    affectedGoal: items[0].title,
                    controls: ["Review", "Revise", "Defer"],
                    title: "Agent OS decision",
                    episodeId: "decision-ui-proof-1",
                    buildId: "build-M-WORK-1")
                content = .loaded(items)
            }
            #endif
        }
        .onChange(of: store.arrival) { _, arrival in
            if arrival != nil { showOperations = true }
        }
        .onChange(of: horizontalSizeClass) { _, sizeClass in
            guard let current = selectedWorkID ?? proofWorkID else { return }
            if sizeClass == .regular {
                selectedWorkID = current
                proofWorkID = nil
            } else {
                proofWorkID = current
                selectedWorkID = nil
            }
        }
        .sheet(isPresented: $showOperator) { OperatorHubView() }
        .sheet(isPresented: $showOperations) { WorkView() }
        .sheet(isPresented: $showCreateWork) {
            NavigationStack {
                ProductWorkCreateView { created in
                    await load()
                    open(created.workId)
                }
            }
            .presentationBackground(DS.bg)
        }
    }

    private var compactWorkspace: some View {
        NavigationStack {
            compactCollection
                .background(DS.bg)
                .navigationTitle("Work")
                .toolbar { operatorToolbar }
                .searchable(text: $query, prompt: "Search Work")
                .refreshable { await load() }
                .navigationDestination(item: $proofWorkID) { workID in
                    ProductWorkDetailView(workID: workID)
                }
        }
    }

    private var regularWorkspace: some View {
        NavigationSplitView {
            NavigationStack {
                regularCollection
                    .background(DS.bg)
                    .navigationTitle("Work")
                    .navigationBarTitleDisplayMode(.inline)
                    .toolbarVisibility(.visible, for: .navigationBar)
                    .toolbar { operatorToolbar }
                    .searchable(text: $query, prompt: "Search Work")
                    .refreshable { await load() }
                    .navigationSplitViewColumnWidth(min: 320, ideal: 400, max: 480)
            }
        } detail: {
            NavigationStack {
                Group {
                    if let selectedWorkID {
                        ProductWorkDetailView(workID: selectedWorkID)
                    } else {
                        ContentUnavailableView(
                            "Select Work",
                            systemImage: "doc.text",
                            description: Text(
                                "Choose Work to review its context, constraints, and related Builds."))
                    }
                }
                .background(DS.bg)
            }
        }
        .navigationSplitViewStyle(.balanced)
    }

    @ToolbarContentBuilder
    private var operatorToolbar: some ToolbarContent {
        ToolbarItem(placement: .primaryAction) {
            Button { showCreateWork = true } label: {
                Image(systemName: "plus")
            }
            .accessibilityLabel("Add Work")
        }
        ToolbarItem(placement: .topBarTrailing) {
            Button { showOperator = true } label: {
                Image(systemName: "ellipsis.circle")
            }
            .accessibilityLabel("Open Operator tools")
        }
    }

    @ViewBuilder
    private var compactCollection: some View {
        switch content {
        case .loading:
            ProgressView("Loading Work…")
        case .failed(let message):
            ProductFailureView(title: "Work unavailable", message: message) {
                content = .loading
                await load()
            }
        case .loaded(let items) where items.isEmpty:
            emptyWorkView
        case .loaded(let items):
            let visible = filtered(items)
            if visible.isEmpty {
                ContentUnavailableView.search(text: query)
            } else {
                List {
                    ForEach(visible) { item in
                        NavigationLink {
                            ProductWorkDetailView(workID: item.workId)
                        } label: {
                            ProductWorkRow(work: item)
                        }
                        if let attention = item.attention,
                           let buildID = attention.apiBuildId {
                            ProductAttentionCard(
                                attention: attention, buildID: buildID)
                        }
                    }
                    workPaginationSection
                }
                .listStyle(.plain)
            }
        }
    }

    @ViewBuilder
    private var regularCollection: some View {
        switch content {
        case .loading:
            ProgressView("Loading Work…")
        case .failed(let message):
            ProductFailureView(title: "Work unavailable", message: message) {
                content = .loading
                await load()
            }
        case .loaded(let items) where items.isEmpty:
            emptyWorkView
        case .loaded(let items):
            let visible = filtered(items)
            if visible.isEmpty {
                ContentUnavailableView.search(text: query)
            } else {
                List(selection: $selectedWorkID) {
                    ForEach(visible) { item in
                        ProductWorkRow(work: item)
                            .tag(item.workId)
                        if let attention = item.attention,
                           let buildID = attention.apiBuildId {
                            ProductAttentionCard(
                                attention: attention, buildID: buildID)
                        }
                    }
                    workPaginationSection
                }
                .listStyle(.sidebar)
            }
        }
    }

    private func load() async {
        guard let client = settings.makeClient() else {
            content = .failed("Add a server and token in Operator settings.")
            return
        }
        do {
            let page: ProductWorkPage = try await client.get(
                "work", namespace: .product)
            content = .loaded(page.work)
            workNextCursor = page.pagination.nextCursor
            olderWorkError = nil
        } catch {
            content = .failed(productErrorMessage(error))
        }
    }

    private var emptyWorkView: some View {
        ContentUnavailableView {
            Label("No Work yet", systemImage: "doc.text")
        } description: {
            Text("Add the first outcome or problem you want Agent OS to keep in context.")
        } actions: {
            Button("Add Work") { showCreateWork = true }
                .buttonStyle(.borderedProminent)
        }
    }

    @ViewBuilder
    private var workPaginationSection: some View {
        if workNextCursor != nil || olderWorkError != nil {
            Section {
                if workNextCursor != nil {
                    Button {
                        Task { await loadOlderWork() }
                    } label: {
                        Label(
                            isLoadingOlderWork ? "Loading older Work…" : "Load older Work",
                            systemImage: isLoadingOlderWork ? "hourglass" : "arrow.down")
                    }
                    .disabled(isLoadingOlderWork)
                }
                if let olderWorkError {
                    Text(olderWorkError)
                        .font(.callout)
                        .foregroundStyle(DS.red)
                }
            }
        }
    }

    private func loadOlderWork() async {
        guard !isLoadingOlderWork, let cursor = workNextCursor,
              case .loaded(let current) = content,
              let client = settings.makeClient() else { return }
        isLoadingOlderWork = true
        olderWorkError = nil
        defer { isLoadingOlderWork = false }
        do {
            let page: ProductWorkPage = try await client.get(
                "work", namespace: .product, query: ["cursor": cursor])
            let known = Set(current.map(\.id))
            content = .loaded(current + page.work.filter { !known.contains($0.id) })
            workNextCursor = page.pagination.nextCursor
        } catch {
            olderWorkError = productErrorMessage(error)
        }
    }

    private func filtered(_ items: [ProductWork]) -> [ProductWork] {
        let needle = query.trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
        guard !needle.isEmpty else { return items }
        return items.filter { work in
            [work.title, work.statusLabel, work.repository.slug,
             work.repository.root]
                .compactMap { $0 }
                .joined(separator: " ")
                .lowercased()
                .contains(needle)
        }
    }

    private func open(_ workID: String) {
        if horizontalSizeClass == .regular {
            selectedWorkID = workID
        } else {
            proofWorkID = workID
        }
    }
}

private struct ProductWorkCreateView: View {
    @Environment(SettingsStore.self) private var settings
    @Environment(AppStore.self) private var store
    @Environment(\.dismiss) private var dismiss
    let onCreated: (ProductWorkDetail) async -> Void

    @State private var text: String
    @State private var repositoryRoot: String
    @State private var errorMessage: String?
    @State private var isSaving = false
    @State private var idempotencyKey = UUID().uuidString
    @State private var showRepositorySettings = false

    private var repositories: [String] { store.knownRepos }
    private var trimmedText: String {
        text.trimmingCharacters(in: .whitespacesAndNewlines)
    }
    private var canSave: Bool {
        !trimmedText.isEmpty && !repositoryRoot.isEmpty && !isSaving
    }

    init(onCreated: @escaping (ProductWorkDetail) async -> Void) {
        self.onCreated = onCreated
        #if DEBUG
        _text = State(initialValue: UserDefaults.standard.string(
            forKey: "agentos-new-work-draft") ?? "")
        _repositoryRoot = State(initialValue: UserDefaults.standard.string(
            forKey: "agentos-new-work-repository") ?? "")
        #else
        _text = State(initialValue: "")
        _repositoryRoot = State(initialValue: "")
        #endif
    }

    var body: some View {
        Form {
            Section("What are you working on?") {
                TextField(
                    "Describe the outcome or problem",
                    text: $text,
                    axis: .vertical)
                    .lineLimit(3...8)
                    .disabled(isSaving)
                    .accessibilityLabel("Work description")
            }

            Section("Project") {
                if !settings.isConfigured {
                    VStack(alignment: .leading, spacing: 8) {
                        Label(
                            "Connect to Agent OS before adding Work.",
                            systemImage: "network.slash")
                            .foregroundStyle(DS.inkDim)
                        Button("Open Settings") {
                            showRepositorySettings = true
                        }
                    }
                } else if repositories.isEmpty,
                          !store.hasLoadedRepositories || store.isRefreshing {
                    ProgressView("Loading repositories…")
                } else if repositories.isEmpty,
                          let registryError = store.repositoryRegistryError {
                    VStack(alignment: .leading, spacing: 8) {
                        Label(
                            registryError.message,
                            systemImage: "exclamationmark.triangle")
                            .foregroundStyle(DS.red)
                        HStack {
                            Button("Try Again") {
                                Task { await store.refreshAll() }
                            }
                            Button("Open Settings") {
                                showRepositorySettings = true
                            }
                        }
                    }
                } else if repositories.isEmpty {
                    VStack(alignment: .leading, spacing: 8) {
                        Label(
                            "No repositories linked.",
                            systemImage: "folder.badge.questionmark")
                            .foregroundStyle(DS.inkDim)
                        Button("Link a Repository") {
                            showRepositorySettings = true
                        }
                    }
                } else if repositories.count == 1 {
                    LabeledContent(
                        "Repository", value: Format.repoName(repositories[0]))
                } else {
                    Picker("Repository", selection: $repositoryRoot) {
                        ForEach(repositories, id: \.self) { root in
                            Text(Format.repoName(root)).tag(root)
                        }
                    }
                }
            }

            if let errorMessage {
                Section {
                    Label(errorMessage, systemImage: "exclamationmark.triangle")
                        .foregroundStyle(DS.red)
                        .accessibilityLabel("Work not added. \(errorMessage)")
                }
            }
        }
        .navigationTitle("New Work")
        .navigationBarTitleDisplayMode(.inline)
        .interactiveDismissDisabled(isSaving)
        .toolbar {
            ToolbarItem(placement: .cancellationAction) {
                Button("Cancel") { dismiss() }
                    .disabled(isSaving)
            }
            ToolbarItem(placement: .confirmationAction) {
                Button("Add") { Task { await save() } }
                    .disabled(!canSave)
            }
        }
        .task {
            let defaultRepository = chooseDefaultRepository()
            #if DEBUG
            if UserDefaults.standard.string(
                    forKey: "agentos-new-work-settings") != nil {
                showRepositorySettings = true
            }
            if UserDefaults.standard.string(
                    forKey: "agentos-submit-new-work") != nil {
                try? await Task.sleep(for: .milliseconds(200))
                await save(repositoryOverride: defaultRepository)
            }
            #endif
        }
        .onChange(of: text) { _, _ in resetRetryIdentity() }
        .onChange(of: repositoryRoot) { _, _ in resetRetryIdentity() }
        .onChange(of: repositories) { _, _ in
            chooseDefaultRepository()
        }
        .sheet(isPresented: $showRepositorySettings) {
            NavigationStack {
                SettingsView(startOnRepositories: settings.isConfigured)
            }
                .presentationBackground(DS.bg)
        }
    }

    @discardableResult
    private func chooseDefaultRepository() -> String {
        guard repositoryRoot.isEmpty else { return repositoryRoot }
        let selected = (
            repositories.contains(store.selectedRepositoryRoot)
            ? store.selectedRepositoryRoot
            : repositories.first ?? "")
        repositoryRoot = selected
        return selected
    }

    private func resetRetryIdentity() {
        guard !isSaving else { return }
        idempotencyKey = UUID().uuidString
        errorMessage = nil
    }

    private func save(repositoryOverride: String? = nil) async {
        let selectedRepository = repositoryOverride ?? repositoryRoot
        guard (!trimmedText.isEmpty && !selectedRepository.isEmpty
                && !isSaving), let client = settings.makeClient() else {
            if settings.makeClient() == nil {
                errorMessage = "Connect to Agent OS in Operator settings first."
            }
            return
        }
        isSaving = true
        errorMessage = nil
        defer { isSaving = false }
        do {
            let created = try await client.createProductWork(
                text: trimmedText,
                repoRoot: selectedRepository,
                idempotencyKey: idempotencyKey)
            await onCreated(created)
            dismiss()
        } catch {
            errorMessage = productErrorMessage(error)
        }
    }
}

private struct ProductWorkDetailView: View {
    @Environment(SettingsStore.self) private var settings
    @Environment(\.dynamicTypeSize) private var typeSize
    @Environment(\.grid) private var grid
    @Environment(\.horizontalSizeClass) private var horizontalSizeClass
    let workID: String
    @State private var content: ProductLoad<ProductWorkDetail> = .loading
    @State private var selectedView: ProductWorkView = .note
    @State private var canvasItems: [ProductWorkCanvasItem] = []
    @State private var selectedCanvasID: String?
    @State private var canvasSaveState: ProductCanvasSaveState = .available
    @State private var isSavingCanvas = false
    @State private var editingCanvasNoteID: String?
    @State private var canvasNoteDraft = ""
    @State private var showCanvasCompare = false
    @State private var noteDraft = ""
    @State private var noteSaveState: ProductNoteSaveState = .available
    @State private var isSavingNote = false
    @State private var suggestionActionState: ProductSuggestionActionState =
        .available
    @State private var isUpdatingSuggestion = false
    @FocusState private var noteComposerFocused: Bool
    @State private var showHandoffConfirmation = false
    @State private var isStartingHandoff = false
    @State private var handoffError: String?
    @State private var handoffIdempotencyKey = UUID().uuidString
    @State private var handoffBuildID: String?

    var body: some View {
        Group {
            switch content {
            case .loading:
                ProgressView("Loading Work…")
            case .failed(let message):
                ProductFailureView(title: "Work unavailable", message: message) {
                    content = .loading
                    await load()
                }
            case .loaded(let work):
                detail(work)
            }
        }
        .background(DS.bg)
        .navigationTitle("Work")
        .navigationBarTitleDisplayMode(.inline)
        .refreshable { await load() }
        .task(id: workID) { await load() }
        .navigationDestination(item: $handoffBuildID) { buildID in
            ProductBuildDetailView(buildID: buildID)
        }
        .confirmationDialog(
            "Ready to plan this Build?",
            isPresented: $showHandoffConfirmation,
            titleVisibility: .visible
        ) {
            Button("Start planning") {
                Task { await startHandoff() }
            }
            Button("Keep working", role: .cancel) {}
        } message: {
            if case .loaded(let work) = content {
                Text(
                    "Agent OS will plan from Revision \(work.handoff.revision.number) in \(work.repository.slug ?? "this project").")
            }
        }
    }

    private func detail(_ work: ProductWorkDetail) -> some View {
        Group {
            if selectedView == .canvas {
                VStack(spacing: 0) {
                    canvasViewBar(work)
                        .padding(.horizontal, 20)
                        .padding(.vertical, 10)
                    if horizontalSizeClass == .regular {
                        canvasDetail(work)
                    } else {
                        compactCanvasReview(work)
                    }
                }
            } else {
                noteDetail(work)
            }
        }
    }

    private func noteDetail(_ work: ProductWorkDetail) -> some View {
        let visibleSections = work.content.sections.filter {
            !Self.isRedundantMetadata($0, work: work)
        }
        let representedSectionContent = Set(
            work.content.sections.flatMap { section in
                [section.body].compactMap { $0 } + (section.items ?? [])
            }.map(Self.workContentKey)
        )
        let standaloneConstraints = work.content.constraints.filter {
            !representedSectionContent.contains(Self.workContentKey($0))
        }
        let hasWorkspaceDetails = !work.content.references.isEmpty
        return ScrollView {
            LazyVStack(alignment: .leading, spacing: 20) {
                VStack(alignment: .leading, spacing: 10) {
                    Text(work.title)
                        .font(.title.weight(.semibold))
                        .foregroundStyle(DS.ink)
                        .fixedSize(horizontal: false, vertical: true)
                    if work.status != "note" {
                        ProductStateLabel(label: work.statusLabel)
                    }
                    workRevisionMetadata(work)
                }
                .accessibilityElement(children: .combine)

                canvasViewBar(work)
                    .frame(maxWidth: 240, alignment: .leading)

                if !visibleSections.isEmpty
                    || !work.content.draftQuestion.isEmpty
                    || !standaloneConstraints.isEmpty {
                    workCard {
                        VStack(alignment: .leading, spacing: 18) {
                            ForEach(
                                Array(visibleSections.enumerated()),
                                id: \.offset
                            ) { index, section in
                                if index > 0 { Divider() }
                                workDocumentSection(
                                    title: section.heading,
                                    body: section.body,
                                    items: section.items ?? [])
                            }

                            if !work.content.draftQuestion.isEmpty {
                                if !visibleSections.isEmpty { Divider() }
                                workDocumentSection(
                                    title: "Open question",
                                    body: work.content.draftQuestion)
                            }

                            if !standaloneConstraints.isEmpty {
                                if !visibleSections.isEmpty
                                    || !work.content.draftQuestion.isEmpty {
                                    Divider()
                                }
                                workDocumentSection(
                                    title: "Must stay true",
                                    items: standaloneConstraints)
                            }
                        }
                    }
                }

                if let suggestion = work.suggestions?.first {
                    contextualSuggestion(suggestion, work: work)
                }

                if !work.content.acceptedSuggestions.isEmpty {
                    acceptedContext(work)
                }

                suggestionStatus

                if hasWorkspaceDetails {
                    VStack(alignment: .leading, spacing: 8) {
                        workSectionLabel("Workspace")
                        workCard {
                            VStack(spacing: 12) {
                                if !work.content.references.isEmpty {
                                    LabeledContent(
                                        "References",
                                        value: String(
                                            work.content.references.count))
                                }
                            }
                        }
                    }
                }

                if !work.relatedBuilds.isEmpty {
                    VStack(alignment: .leading, spacing: 8) {
                        workSectionLabel("Builds")
                        workCard {
                            VStack(spacing: 0) {
                                ForEach(Array(work.relatedBuilds.enumerated()),
                                        id: \.element.id) { index, build in
                                    if index > 0 { Divider() }
                                    NavigationLink {
                                        ProductBuildDetailView(
                                            buildID: build.apiID)
                                    } label: {
                                        VStack(
                                            alignment: .leading, spacing: 5
                                        ) {
                                            Text(build.title)
                                                .font(.headline)
                                                .lineLimit(
                                                    typeSize.isAccessibilitySize
                                                    ? nil : 3)
                                            ProductStateLabel(
                                                label: build.statusLabel)
                                        }
                                        .frame(
                                            maxWidth: .infinity,
                                            alignment: .leading)
                                        .padding(.vertical, 10)
                                        .accessibilityElement(children: .combine)
                                    }
                                    if let attention = build.attention {
                                        ProductAttentionCard(
                                            attention: attention,
                                            buildID: build.apiID)
                                    }
                                }
                            }
                        }
                    }
                }

                if work.handoff.eligible {
                    workCard {
                        VStack(alignment: .leading, spacing: 12) {
                            VStack(alignment: .leading, spacing: 6) {
                                Label(
                                    "Ready when you are",
                                    systemImage: "shippingbox")
                                    .font(.headline)
                                Text(
                                    "I’ll turn this exact Work revision into a Build and bring the result back here.")
                                    .font(.callout)
                                    .foregroundStyle(DS.inkDim)
                            }
                            .accessibilityElement(children: .combine)

                            Button("Handle it") {
                                Task { await prepareHandoff(work) }
                            }
                            .buttonStyle(.borderedProminent)
                            .disabled(isStartingHandoff)

                            Button("Keep working") {
                                noteComposerFocused = true
                            }
                            .buttonStyle(.bordered)

                            if isStartingHandoff {
                                HStack(spacing: 8) {
                                    ProgressView()
                                    Text("Starting planning…")
                                }
                                .foregroundStyle(DS.inkDim)
                            }

                            if let handoffError {
                                Label(
                                    handoffError,
                                    systemImage: "exclamationmark.triangle")
                                    .foregroundStyle(DS.red)
                                Button("Try Again") {
                                    Task { await startHandoff() }
                                }
                                .disabled(isStartingHandoff)
                            }
                        }
                    }
                } else if work.status == "planning" {
                    VStack(alignment: .leading, spacing: 8) {
                        workSectionLabel("Getting ready")
                        workCard {
                            Label(
                                "Planning is using this exact Work revision. No action is repeated automatically.",
                                systemImage: "ellipsis.circle")
                                .foregroundStyle(DS.inkDim)
                        }
                    }
                }
            }
            .padding(.horizontal, 20)
            .padding(.vertical, 20)
            .padding(.bottom, 80)
        }
        .background(DS.bg)
        .scrollDismissesKeyboard(.interactively)
        .safeAreaInset(edge: .bottom, spacing: 0) {
            if work.handoff.eligible {
                noteComposer(work)
            }
        }
    }

    private func noteComposer(_ work: ProductWorkDetail) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .bottom, spacing: 10) {
                TextField(
                    "Add context or a question…",
                    text: $noteDraft,
                    axis: .vertical)
                    .lineLimit(1...4)
                    .textFieldStyle(.plain)
                    .focused($noteComposerFocused)
                    .accessibilityIdentifier("work-note-draft")
                    .onChange(of: noteDraft) { _, draft in
                        preserveNoteDraft(draft, for: work)
                    }

                Button {
                    Task { _ = await saveNote(work) }
                } label: {
                    Image(systemName: "arrow.up.circle.fill")
                        .font(.title2)
                        .frame(width: 44, height: 44)
                }
                .buttonStyle(.plain)
                .foregroundStyle(canSaveNote(work) ? DS.ink : DS.inkDim)
                .disabled(!canSaveNote(work))
                .accessibilityLabel("Save context")
            }

            noteStatus(work)
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 10)
        .background(.bar)
        .overlay(alignment: .top) { Divider() }
    }

    @ViewBuilder
    private func noteStatus(_ work: ProductWorkDetail) -> some View {
        switch noteSaveState {
        case .available:
            EmptyView()
        case .unsaved:
            Label("Unsaved on this device", systemImage: "circle.dotted")
                .foregroundStyle(DS.inkDim)
        case .saving:
            HStack(spacing: 8) {
                ProgressView().controlSize(.small)
                Text("Saving context…")
            }
            .foregroundStyle(DS.inkDim)
        case .saved(let revision):
            Label("Saved · Revision \(revision)",
                  systemImage: "checkmark.circle.fill")
                .foregroundStyle(DS.green)
        case .conflict:
            noteRecovery(
                "Changed elsewhere. Your draft is still here.",
                systemImage: "arrow.triangle.2.circlepath",
                action: "Reload") { Task { await reloadKeepingNoteDraft() } }
        case .readOnly:
            Label("This Work is read-only. Your draft is kept on this device.",
                  systemImage: "lock")
                .foregroundStyle(DS.inkDim)
        case .failed(let message):
            noteRecovery(message, systemImage: "wifi.exclamationmark",
                         action: "Try Again") {
                Task { _ = await saveNote(work) }
            }
        }
    }

    private func noteRecovery(
        _ message: String, systemImage: String, action: String,
        perform: @escaping () -> Void
    ) -> some View {
        HStack(spacing: 10) {
            Label(message, systemImage: systemImage)
                .fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 4)
            Button(action, action: perform).buttonStyle(.bordered)
        }
        .foregroundStyle(DS.red)
    }

    private func contextualSuggestion(
        _ suggestion: ProductWorkSuggestion, work: ProductWorkDetail
    ) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            workSectionLabel("From related work")
            workCard {
                VStack(alignment: .leading, spacing: 14) {
                    Label("Worth considering", systemImage: "sparkles")
                        .font(.headline)
                        .foregroundStyle(DS.ink)
                    Text(suggestion.text)
                        .font(.body)
                        .foregroundStyle(DS.ink)
                        .fixedSize(horizontal: false, vertical: true)
                        .textSelection(.enabled)
                    ViewThatFits(in: .horizontal) {
                        HStack(spacing: 10) {
                            askSuggestionButton(suggestion, work: work)
                            useSuggestionButton(suggestion, work: work)
                        }
                        VStack(spacing: 8) {
                            askSuggestionButton(suggestion, work: work)
                            useSuggestionButton(suggestion, work: work)
                        }
                    }
                }
            }
        }
    }

    private func askSuggestionButton(
        _ suggestion: ProductWorkSuggestion, work: ProductWorkDetail
    ) -> some View {
        Button {
            askAboutSuggestion(suggestion, in: work)
        } label: {
            Label("Ask about this", systemImage: "bubble.left")
                .frame(maxWidth: .infinity, minHeight: 44)
        }
        .buttonStyle(.bordered)
        .disabled(!suggestionActionsEnabled)
        .accessibilityHint("Adds a question to your unsaved draft.")
    }

    private func useSuggestionButton(
        _ suggestion: ProductWorkSuggestion, work: ProductWorkDetail
    ) -> some View {
        Button {
            Task { await useSuggestion(suggestion, in: work) }
        } label: {
            Label("Use suggestion", systemImage: "sparkles")
                .frame(maxWidth: .infinity, minHeight: 44)
        }
        .buttonStyle(.borderedProminent)
        .disabled(!suggestionActionsEnabled)
        .accessibilityHint(
            "Adds this source to accepted context without changing your draft.")
    }

    private func acceptedContext(_ work: ProductWorkDetail) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            workSectionLabel("Accepted context")
            workCard {
                VStack(alignment: .leading, spacing: 14) {
                    ForEach(Array(work.content.acceptedSuggestions.enumerated()),
                            id: \.element.id) { index, suggestion in
                        if index > 0 { Divider() }
                        Label {
                            Text(suggestion.text)
                                .font(.body)
                                .foregroundStyle(DS.ink)
                                .fixedSize(horizontal: false, vertical: true)
                                .textSelection(.enabled)
                        } icon: {
                            Image(systemName: "checkmark.circle.fill")
                                .foregroundStyle(DS.green)
                        }
                    }
                    if work.undoAvailable == true {
                        Divider()
                        Button {
                            Task { await undoSuggestion(in: work) }
                        } label: {
                            Label("Undo suggestion", systemImage: "arrow.uturn.backward")
                                .frame(minHeight: 44)
                        }
                        .buttonStyle(.bordered)
                        .disabled(!suggestionActionsEnabled)
                        .accessibilityHint(
                            "Restores the preceding Work content as a new revision.")
                    }
                }
            }
        }
    }

    @ViewBuilder
    private var suggestionStatus: some View {
        switch suggestionActionState {
        case .available:
            EmptyView()
        case .accepting:
            Label("Adding accepted context…", systemImage: "ellipsis.circle")
                .foregroundStyle(DS.inkDim)
        case .accepted:
            Label("Added to accepted context.",
                  systemImage: "checkmark.circle.fill")
                .foregroundStyle(DS.green)
        case .undoing:
            Label("Restoring the preceding revision…",
                  systemImage: "arrow.uturn.backward.circle")
                .foregroundStyle(DS.inkDim)
        case .conflict:
            noteRecovery(
                "This Work changed elsewhere. Nothing was repeated.",
                systemImage: "arrow.triangle.2.circlepath",
                action: "Reload") { Task { await reloadKeepingNoteDraft() } }
        case .readOnly:
            Label("This Work is read-only. No suggestion was changed.",
                  systemImage: "lock")
                .foregroundStyle(DS.inkDim)
        case .failed(let message):
            Label(message, systemImage: "exclamationmark.triangle")
                .foregroundStyle(DS.red)
                .fixedSize(horizontal: false, vertical: true)
        }
    }

    private var suggestionActionsEnabled: Bool {
        guard !isUpdatingSuggestion else { return false }
        return suggestionActionState != .conflict
            && suggestionActionState != .readOnly
    }

    @ViewBuilder
    private func workRevisionMetadata(_ work: ProductWorkDetail) -> some View {
        if typeSize.isAccessibilitySize {
            VStack(alignment: .leading, spacing: 6) {
                Label("Revision \(work.revision.number)",
                      systemImage: "clock.arrow.circlepath")
                if let slug = work.repository.slug, !slug.isEmpty {
                    Text(slug)
                }
            }
            .font(.caption)
            .foregroundStyle(DS.inkDim)
        } else {
            HStack(spacing: 8) {
                Label("Revision \(work.revision.number)",
                      systemImage: "clock.arrow.circlepath")
                if let slug = work.repository.slug, !slug.isEmpty {
                    Text(slug)
                }
            }
            .font(.caption)
            .foregroundStyle(DS.inkDim)
        }
    }

    private func workDocumentSection(
        title: String, body: String? = nil, items: [String] = []
    ) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(title)
                .font(.headline)
                .foregroundStyle(DS.ink)
            if let body, !body.isEmpty {
                Text(body)
                    .font(.body)
                    .foregroundStyle(DS.ink)
                    .textSelection(.enabled)
            }
            ForEach(items, id: \.self) { item in
                Text("• \(item)")
                    .font(.body)
                    .foregroundStyle(DS.inkDim)
                    .textSelection(.enabled)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func workSectionLabel(_ title: String) -> some View {
        Text(title)
            .font(.headline)
            .foregroundStyle(DS.inkDim)
            .padding(.horizontal, 4)
    }

    private func workCard<Content: View>(
        @ViewBuilder content: () -> Content
    ) -> some View {
        content()
            .padding(20)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(DS.surface, in: RoundedRectangle(cornerRadius: 16))
            .overlay {
                RoundedRectangle(cornerRadius: 16)
                    .stroke(DS.line.opacity(0.7), lineWidth: 1)
            }
    }

    private func startHandoff() async {
        guard !isStartingHandoff, case .loaded(let work) = content,
              work.handoff.eligible, let client = settings.makeClient() else {
            return
        }
        isStartingHandoff = true
        handoffError = nil
        defer { isStartingHandoff = false }
        do {
            let response = try await client.handleProductWork(
                workID: work.workId,
                revisionDigest: work.handoff.revision.digest,
                idempotencyKey: handoffIdempotencyKey)
            if let build = response.build {
                handoffBuildID = build.apiID
                return
            }
            await load()
        } catch let error as APIError where error.httpStatus == 409 {
            handoffError =
                "This Work changed elsewhere. Reload it before starting planning."
        } catch {
            handoffError = productErrorMessage(error)
        }
    }

    private func prepareHandoff(_ work: ProductWorkDetail) async {
        guard !isSavingNote else { return }
        if noteDraft != work.content.draftQuestion {
            guard await saveNote(work) else { return }
        }
        showHandoffConfirmation = true
    }

    private func canSaveNote(_ work: ProductWorkDetail) -> Bool {
        guard !isSavingNote, noteDraft != work.content.draftQuestion else {
            return false
        }
        return noteSaveState != .conflict && noteSaveState != .readOnly
    }

    private func saveNote(_ work: ProductWorkDetail) async -> Bool {
        guard canSaveNote(work) else {
            return noteDraft == work.content.draftQuestion
        }
        guard let client = settings.makeClient() else {
            noteSaveState = .failed("Not saved. Connect to Agent OS.")
            return false
        }
        isSavingNote = true
        noteSaveState = .saving
        defer { isSavingNote = false }
        do {
            let updated = try await client.reviseProductNote(
                workID: work.workId,
                baseRevisionDigest: work.revision.digest,
                draftQuestion: noteDraft)
            content = .loaded(updated)
            canvasItems = seededCanvasItems(updated)
            clearPreservedNoteDraft(for: updated)
            noteSaveState = .saved(updated.revision.number)
            return true
        } catch let error as APIError
        where error.httpStatus == 409 && error.code == "work.read_only" {
            noteSaveState = .readOnly
        } catch let error as APIError where error.httpStatus == 409 {
            noteSaveState = .conflict
        } catch {
            noteSaveState = .failed(productErrorMessage(error))
        }
        return false
    }

    private func askAboutSuggestion(
        _ suggestion: ProductWorkSuggestion, in work: ProductWorkDetail
    ) {
        let question = suggestion.questionPrompt.trimmingCharacters(
            in: .whitespacesAndNewlines)
        guard !question.isEmpty else { return }
        if !noteDraft.contains(question) {
            let current = noteDraft.trimmingCharacters(in: .whitespacesAndNewlines)
            noteDraft = current.isEmpty ? question : current + "\n\n" + question
            preserveNoteDraft(noteDraft, for: work)
        }
        noteComposerFocused = true
    }

    private func useSuggestion(
        _ suggestion: ProductWorkSuggestion, in work: ProductWorkDetail
    ) async {
        guard suggestionActionsEnabled,
              let client = settings.makeClient() else { return }
        isUpdatingSuggestion = true
        suggestionActionState = .accepting
        defer { isUpdatingSuggestion = false }
        do {
            let response = try await client.acceptProductSuggestion(
                workID: work.workId,
                suggestionID: suggestion.id,
                baseRevisionDigest: work.revision.digest)
            applySuggestionWork(response.work)
            suggestionActionState = .accepted
        } catch let error as APIError
        where error.httpStatus == 409 && error.code == "work.read_only" {
            suggestionActionState = .readOnly
        } catch let error as APIError where error.httpStatus == 409 {
            suggestionActionState = .conflict
        } catch {
            suggestionActionState = .failed(productErrorMessage(error))
        }
    }

    private func undoSuggestion(in work: ProductWorkDetail) async {
        guard suggestionActionsEnabled,
              let client = settings.makeClient() else { return }
        isUpdatingSuggestion = true
        suggestionActionState = .undoing
        defer { isUpdatingSuggestion = false }
        do {
            let updated = try await client.undoProductSuggestion(
                workID: work.workId,
                baseRevisionDigest: work.revision.digest)
            applySuggestionWork(updated)
            suggestionActionState = .available
        } catch let error as APIError
        where error.httpStatus == 409 && error.code == "work.read_only" {
            suggestionActionState = .readOnly
        } catch let error as APIError where error.httpStatus == 409 {
            suggestionActionState = .conflict
        } catch {
            suggestionActionState = .failed(productErrorMessage(error))
        }
    }

    private func applySuggestionWork(_ updated: ProductWorkDetail) {
        content = .loaded(updated)
        canvasItems = seededCanvasItems(updated)
        if !canvasItems.contains(where: { $0.id == selectedCanvasID }) {
            selectedCanvasID = canvasCards(updated).first?.id
        }
        canvasSaveState = .available
        handoffError = nil
        handoffIdempotencyKey = UUID().uuidString
        preserveNoteDraft(noteDraft, for: updated)
    }

    private func reloadKeepingNoteDraft() async {
        let draft = noteDraft
        await load()
        noteDraft = draft
        if case .loaded(let work) = content {
            preserveNoteDraft(draft, for: work)
        }
    }

    private func noteDraftKey(for work: ProductWorkDetail) -> String {
        "agentos.work.note-draft.\(work.workId)"
    }

    private func preserveNoteDraft(
        _ draft: String, for work: ProductWorkDetail
    ) {
        let key = noteDraftKey(for: work)
        if draft == work.content.draftQuestion {
            UserDefaults.standard.removeObject(forKey: key)
            if noteSaveState != .saving { noteSaveState = .available }
        } else {
            UserDefaults.standard.set(draft, forKey: key)
            if noteSaveState != .saving && noteSaveState != .conflict
                && noteSaveState != .readOnly {
                noteSaveState = .unsaved
            }
        }
    }

    private func clearPreservedNoteDraft(for work: ProductWorkDetail) {
        UserDefaults.standard.removeObject(forKey: noteDraftKey(for: work))
    }

    private func canvasViewBar(_ work: ProductWorkDetail) -> some View {
        VStack(spacing: 8) {
            Picker("Work view", selection: Binding(
                get: { selectedView },
                set: { view in
                    guard view != selectedView else { return }
                    selectedView = view
                    Task { await saveCanvas(work, view: view) }
                })) {
                ForEach(ProductWorkView.allCases) { view in
                    Text(view.rawValue).tag(view)
                }
            }
            .pickerStyle(.segmented)
            .frame(maxWidth: horizontalSizeClass == .regular ? 480 : .infinity)
            .accessibilityLabel("Work view")

            if selectedView == .canvas || canvasSaveState != .available {
                canvasStatus(work)
            }
        }
    }

    @ViewBuilder
    private func canvasStatus(_ work: ProductWorkDetail) -> some View {
        switch canvasSaveState {
        case .available:
            Label("Revision \(work.revision.number)",
                  systemImage: "clock.arrow.circlepath")
                .font(.caption)
                .foregroundStyle(DS.inkDim)
        case .saving:
            HStack(spacing: 8) {
                ProgressView().controlSize(.small)
                Text("Saving arrangement…")
            }
            .font(.caption)
            .foregroundStyle(DS.inkDim)
        case .saved(let revision):
            Label("Saved · Revision \(revision)",
                  systemImage: "checkmark.circle.fill")
                .font(.caption)
                .foregroundStyle(DS.green)
        case .unsaved(let message):
            HStack(spacing: 12) {
                Label(message, systemImage: "wifi.exclamationmark")
                    .foregroundStyle(DS.red)
                Spacer(minLength: 8)
                Button("Try Again") {
                    Task { await saveCanvas(work, view: selectedView) }
                }
                .buttonStyle(.bordered)
            }
        case .conflict:
            HStack(spacing: 12) {
                Label("Changed elsewhere. Your arrangement is still here.",
                      systemImage: "arrow.triangle.2.circlepath")
                    .foregroundStyle(DS.red)
                Spacer(minLength: 8)
                Button("Reload") { Task { await load() } }
                    .buttonStyle(.bordered)
            }
        case .readOnly:
            Label("This Work is read-only. Its Canvas can be reviewed, not arranged.",
                  systemImage: "lock")
                .font(.caption)
                .foregroundStyle(DS.inkDim)
        }
    }

    private func canvasDetail(_ work: ProductWorkDetail) -> some View {
        let cards = canvasCards(work)
        return VStack(spacing: 0) {
            canvasRevisionBar(work)
            if cards.isEmpty {
                ContentUnavailableView(
                    "Nothing to arrange",
                    systemImage: "rectangle.3.group",
                    description: Text("Add sections in Note, then arrange them here."))
            } else if typeSize.isAccessibilitySize {
                accessibleCanvas(cards)
                    .layoutPriority(1)
            } else {
                GeometryReader { geometry in
                    ScrollView([.horizontal, .vertical]) {
                        ZStack(alignment: .topLeading) {
                            ForEach(cards) { card in
                                ProductCanvasSectionCard(
                                    card: card,
                                    position: canvasPosition(
                                        id: card.id, index: card.index),
                                    scale: canvasScale,
                                    isSelected: selectedCanvasID == card.id,
                                    isReadOnly: canvasSaveState == .readOnly,
                                    select: { selectedCanvasID = card.id },
                                    editNote: { editCanvasNote(card) },
                                    isSaving: isSavingCanvas,
                                    move: { delta in
                                        moveCanvasItem(card.id, by: delta,
                                                       in: work)
                                    })
                                    .zIndex(selectedCanvasID == card.id ? 1 : 0)
                            }
                        }
                        .frame(
                            width: max(
                                geometry.size.width,
                                canvasBoardWidth * canvasScale),
                            height: max(
                                geometry.size.height,
                                canvasBoardHeight * canvasScale),
                            alignment: .topLeading)
                        .padding(24 * canvasScale)
                    }
                    .background(DS.bg)
                }
            }
            if !cards.isEmpty, let selectedCanvasID,
               let card = cards.first(where: { $0.id == selectedCanvasID }) {
                canvasMoveBar(card, work: work)
                if editingCanvasNoteID == card.id {
                    canvasNoteEditor(card, work: work)
                }
            }
        }
        .overlay { canvasKeyboardCommands(work).opacity(0).frame(width: 0, height: 0).accessibilityHidden(true) }
        .navigationTitle("Canvas")
    }

    // A keyboard shortcut keeps the action of the first render. Each action
    // reads the Work and the selection when the key is pressed.
    private func canvasKeyboardCommands(_ work: ProductWorkDetail) -> some View {
        HStack {
            Button("Next card") { selectCanvasCard(offset: 1) }
                .keyboardShortcut("]", modifiers: .command)
            Button("Previous card") { selectCanvasCard(offset: -1) }
                .keyboardShortcut("[", modifiers: .command)
            Button("Move left 100 points") { moveSelectedCanvasCard(by: CGSize(width: -100, height: 0)) }
                .keyboardShortcut(.leftArrow, modifiers: .shift)
            Button("Move up 100 points") { moveSelectedCanvasCard(by: CGSize(width: 0, height: -100)) }
                .keyboardShortcut(.upArrow, modifiers: .shift)
            Button("Move down 100 points") { moveSelectedCanvasCard(by: CGSize(width: 0, height: 100)) }
                .keyboardShortcut(.downArrow, modifiers: .shift)
            Button("Move right 100 points") { moveSelectedCanvasCard(by: CGSize(width: 100, height: 0)) }
                .keyboardShortcut(.rightArrow, modifiers: .shift)
        }
        .disabled(canvasCards(work).isEmpty)
    }

    private func selectCanvasCard(offset: Int) {
        guard case .loaded(let work) = content else { return }
        let cards = canvasCards(work)
        guard !cards.isEmpty else { return }
        let index = cards.firstIndex { $0.id == selectedCanvasID } ?? 0
        selectedCanvasID = cards[(index + offset + cards.count) % cards.count].id
    }

    private func moveSelectedCanvasCard(by delta: CGSize) {
        guard case .loaded(let work) = content,
              let id = selectedCanvasID ?? canvasCards(work).first?.id else { return }
        moveCanvasItem(id, by: delta, in: work)
    }

    @ViewBuilder
    private func canvasRevisionBar(_ work: ProductWorkDetail) -> some View {
        let changes = work.content.canvasChanges
        let previous = changes?.previousRevisionNumber
        if previous != nil || work.canvasUndoAvailable == true {
            VStack(alignment: .leading, spacing: 12) {
                HStack(spacing: 12) {
                    if let previous {
                        ActionButton(
                            title: "Compare with revision \(previous)"
                        ) {
                            showCanvasCompare.toggle()
                        }
                        .accessibilityIdentifier("canvas-compare-toggle")
                        .accessibilityValue(showCanvasCompare ? "Shown" : "Hidden")
                    }
                    Spacer(minLength: 8)
                    if work.canvasUndoAvailable == true {
                        ActionButton(
                            title: "Undo arrangement", busy: isSavingCanvas
                        ) {
                            Task { await undoCanvasArrangement(in: work) }
                        }
                        .accessibilityIdentifier("canvas-undo-arrangement")
                        .disabled(canvasSaveState == .readOnly)
                    }
                }
                if showCanvasCompare, let changes, let previous {
                    canvasComparePanel(changes, previous: previous, work: work)
                }
            }
            .padding(.horizontal, 20)
            .padding(.vertical, 10)
            .background(DS.bg)
        }
    }

    private func canvasComparePanel(
        _ changes: ProductCanvasChanges, previous: Int,
        work: ProductWorkDetail
    ) -> some View {
        let groups: [(kind: String, title: String, ids: [String])] = [
            ("moved", "Moved", changes.moved),
            ("added", "Added", changes.added),
            ("removed", "Removed", changes.removed),
            ("annotated", "Annotated", changes.annotated),
        ]
        let layout = typeSize.isAccessibilitySize
            ? AnyLayout(VStackLayout(alignment: .leading, spacing: 16))
            : AnyLayout(HStackLayout(alignment: .top, spacing: 16))
        return CardView {
            layout {
                ForEach(groups, id: \.kind) { group in
                    VStack(alignment: .leading, spacing: 6) {
                        SectionHeader(title: group.title)
                            .accessibilityIdentifier(
                                "canvas-compare-\(group.kind)-heading")
                        if group.ids.isEmpty {
                            Text("None")
                                .font(DSType.caption.font)
                                .foregroundStyle(DS.inkDim)
                        }
                        ForEach(group.ids, id: \.self) { id in
                            Text(canvasSectionHeading(id, in: work))
                                .font(DSType.narrative.font)
                                .foregroundStyle(DS.ink)
                                .fixedSize(horizontal: false, vertical: true)
                                .accessibilityIdentifier(
                                    "canvas-compare-\(group.kind)-row-\(id)")
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .accessibilityElement(children: .contain)
                    .accessibilityIdentifier("canvas-compare-\(group.kind)")
                }
            }
            .padding(16)
        }
        .accessibilityElement(children: .contain)
        .accessibilityLabel("Changes since revision \(previous)")
        .accessibilityIdentifier("canvas-compare-panel")
    }

    /// Names a Canvas item by its section heading, falling back to the id
    /// when the section is no longer part of this revision.
    private func canvasSectionHeading(
        _ id: String, in work: ProductWorkDetail
    ) -> String {
        if id == "accepted-context" { return "Accepted context" }
        if id.hasPrefix("section-"), let index = Int(id.dropFirst(8)),
           work.content.sections.indices.contains(index) {
            return work.content.sections[index].heading
        }
        return id
    }

    private func undoCanvasArrangement(in work: ProductWorkDetail) async {
        guard !isSavingCanvas, canvasSaveState != .readOnly,
              work.canvasUndoAvailable == true else { return }
        guard let client = settings.makeClient() else {
            canvasSaveState = .unsaved("Not saved. Connect to Agent OS.")
            return
        }
        isSavingCanvas = true
        canvasSaveState = .saving
        defer { isSavingCanvas = false }
        do {
            let updated = try await client.undoProductSuggestion(
                workID: work.workId,
                baseRevisionDigest: work.revision.digest)
            content = .loaded(updated)
            canvasItems = seededCanvasItems(updated)
            if !canvasItems.contains(where: { $0.id == selectedCanvasID }) {
                selectedCanvasID = canvasCards(updated).first?.id
            }
            editingCanvasNoteID = nil
            canvasSaveState = .saved(updated.revision.number)
        } catch let error as APIError
        where error.httpStatus == 409 && error.code == "work.read_only" {
            canvasItems = seededCanvasItems(work)
            canvasSaveState = .readOnly
        } catch let error as APIError where error.httpStatus == 409 {
            canvasSaveState = .conflict
        } catch {
            canvasSaveState = .unsaved(productErrorMessage(error))
        }
    }

    private func accessibleCanvas(_ cards: [ProductCanvasCard]) -> some View {
        ScrollView {
            LazyVStack(alignment: .leading, spacing: 16) {
                Label(
                    "Sections use a list for larger text. Select one, then use the move controls below to arrange it on the Canvas.",
                    systemImage: "text.justify.left")
                    .font(DSType.narrative.font)
                    .foregroundStyle(DS.inkDim)
                    .fixedSize(horizontal: false, vertical: true)

                ForEach(cards) { card in
                    ProductAccessibleCanvasCard(
                        card: card,
                        position: canvasPosition(id: card.id, index: card.index),
                        isSelected: selectedCanvasID == card.id,
                        isReadOnly: canvasSaveState == .readOnly,
                        select: { selectedCanvasID = card.id })
                    canvasNoteButton(card)
                }
            }
            .padding(20)
        }
        .background(DS.bg)
    }

    private func compactCanvasReview(_ work: ProductWorkDetail) -> some View {
        let cards = canvasCards(work)
        return ScrollView {
            LazyVStack(alignment: .leading, spacing: 14) {
                VStack(alignment: .leading, spacing: 6) {
                    Text(work.title)
                        .font(.title3.weight(.semibold))
                        .foregroundStyle(DS.ink)
                        .lineLimit(typeSize.isAccessibilitySize ? nil : 4)
                    Label("Review here. Arrange on iPad or desktop.",
                          systemImage: "hand.draw")
                        .font(.subheadline)
                        .foregroundStyle(DS.inkDim)
                }
                .frame(maxWidth: .infinity, alignment: .leading)

                if cards.isEmpty {
                    ContentUnavailableView(
                        "Nothing to review",
                        systemImage: "rectangle.3.group",
                        description: Text(
                            "Add sections in Note, then return to Canvas."))
                } else {
                    ForEach(cards) { card in
                        ProductCanvasReviewCard(card: card)
                    }
                }
            }
            .padding(20)
        }
        .background(DS.bg)
        .navigationTitle("Canvas")
        .navigationBarTitleDisplayMode(.inline)
    }

    private func canvasMoveBar(
        _ card: ProductCanvasCard, work: ProductWorkDetail
    ) -> some View {
        let controls = HStack(spacing: 8) {
            moveButton("Move left", systemImage: "arrow.left",
                       shortcut: .leftArrow, delta: CGSize(width: -20, height: 0),
                       cardID: card.id, work: work)
            moveButton("Move up", systemImage: "arrow.up",
                       shortcut: .upArrow, delta: CGSize(width: 0, height: -20),
                       cardID: card.id, work: work)
            moveButton("Move down", systemImage: "arrow.down",
                       shortcut: .downArrow, delta: CGSize(width: 0, height: 20),
                       cardID: card.id, work: work)
            moveButton("Move right", systemImage: "arrow.right",
                       shortcut: .rightArrow, delta: CGSize(width: 20, height: 0),
                       cardID: card.id, work: work)
        }
        return Group {
            if typeSize.isAccessibilitySize {
                VStack(alignment: .leading, spacing: 10) {
                    Text(card.heading)
                        .font(DSType.narrative.font.weight(.semibold))
                        .fixedSize(horizontal: false, vertical: true)
                    Text(canvasPositionLabel(card))
                        .font(DSType.caption.font)
                        .foregroundStyle(DS.inkDim)
                    controls
                    canvasNoteButton(card)
                }
            } else {
                HStack(spacing: 8) {
                    Text(card.heading)
                        .font(.subheadline.weight(.semibold))
                        .lineLimit(1)
                    Spacer(minLength: 12)
                    controls
                    canvasNoteButton(card)
                }
            }
        }
        .padding(.horizontal, 20)
        .padding(.vertical, 10)
        .fixedSize(horizontal: false, vertical: true)
        .background(.bar)
        .accessibilityElement(children: .contain)
    }

    private func canvasNoteButton(_ card: ProductCanvasCard) -> some View {
        Button { editCanvasNote(card) } label: {
            Text(card.note?.isEmpty == false ? "Edit note" : "Add note")
                .frame(minWidth: DS.touchMinPt, minHeight: DS.touchMinPt)
        }
        .buttonStyle(.bordered)
        .disabled(isSavingCanvas || canvasSaveState == .readOnly)
    }

    private func editCanvasNote(_ card: ProductCanvasCard) {
        selectedCanvasID = card.id
        if editingCanvasNoteID != card.id {
            canvasNoteDraft = card.note ?? ""
            editingCanvasNoteID = card.id
        }
    }

    private func canvasNoteEditor(
        _ card: ProductCanvasCard, work: ProductWorkDetail
    ) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("Note for \(card.heading)")
                .font(DSType.narrative.font.weight(.semibold))
                .foregroundStyle(DS.ink)
            TextEditor(text: Binding(
                get: { canvasNoteDraft },
                set: { canvasNoteDraft = String($0.prefix(500)) }))
                .font(DSType.narrative.font)
                .foregroundStyle(DS.ink)
                .scrollContentBackground(.hidden)
                .frame(minHeight: 80, maxHeight: 140)
                .accessibilityIdentifier("canvas-note-editor")
                .disabled(isSavingCanvas || canvasSaveState == .readOnly)
            HStack {
                Text("\(canvasNoteDraft.count)/500")
                    .font(DSType.caption.font)
                    .foregroundStyle(DS.inkDim)
                Spacer()
                Button("Cancel") { editingCanvasNoteID = nil }
                    .disabled(isSavingCanvas)
                Button("Save note") {
                    Task { await saveCanvas(work, view: .canvas) }
                }
                .buttonStyle(.borderedProminent)
                .tint(DS.green)
                .disabled(isSavingCanvas || canvasSaveState == .readOnly)
            }
        }
        .padding(16)
        .background(DS.surface)
    }

    private func moveButton(
        _ label: String, systemImage: String, shortcut: KeyEquivalent,
        delta: CGSize, cardID: String, work: ProductWorkDetail
    ) -> some View {
        Button {
            moveCanvasItem(cardID, by: delta, in: work)
        } label: {
            Image(systemName: systemImage)
                .frame(minWidth: DS.touchMinPt, minHeight: DS.touchMinPt)
        }
        .buttonStyle(.bordered)
        .keyboardShortcut(shortcut, modifiers: [])
        .accessibilityLabel(label)
        .disabled(isSavingCanvas || canvasSaveState == .readOnly)
    }

    private func canvasPositionLabel(_ card: ProductCanvasCard) -> String {
        let position = canvasPosition(id: card.id, index: card.index)
        return "Canvas position \(Int(position.x)), \(Int(position.y))"
    }

    private func canvasCards(_ work: ProductWorkDetail) -> [ProductCanvasCard] {
        var cards = work.content.sections.enumerated()
            .filter { !Self.isRedundantMetadata($0.element, work: work) }
            .enumerated().map { layoutIndex, entry in
                let (sectionIndex, section) = entry
                let body = [section.body].compactMap { $0 }
                    + (section.items ?? [])
                return ProductCanvasCard(
                    id: "section-\(sectionIndex)", index: layoutIndex,
                    heading: section.heading,
                    body: body.joined(separator: "\n"))
            }
        if !work.content.acceptedSuggestions.isEmpty {
            cards.append(ProductCanvasCard(
                id: "accepted-context", index: cards.count,
                heading: "Accepted context",
                body: work.content.acceptedSuggestions
                    .map(\.text).joined(separator: "\n")))
        }
        return cards.map { card in
            var annotated = card
            annotated.note = canvasItems.first { $0.id == card.id }?.note
            return annotated
        }
    }

    private func seededCanvasItems(_ work: ProductWorkDetail)
    -> [ProductWorkCanvasItem] {
        let saved = Dictionary(uniqueKeysWithValues:
            work.content.canvas.items.map { ($0.id, $0) })
        return canvasCards(work).map { card in
            saved[card.id] ?? ProductWorkCanvasItem(
                id: card.id,
                x: 24 + (card.index % 2) * 320,
                y: 24 + (card.index / 2) * 220)
        }
    }

    private func canvasPosition(id: String, index: Int) -> CGPoint {
        let item = canvasItems.first(where: { $0.id == id })
            ?? ProductWorkCanvasItem(
                id: id, x: 24 + (index % 2) * 320,
                y: 24 + (index / 2) * 220)
        return CGPoint(x: item.x, y: item.y)
    }

    private var canvasBoardWidth: CGFloat {
        CGFloat(canvasItems.map(\.x).max() ?? 640) + 320
    }

    private var canvasBoardHeight: CGFloat {
        CGFloat(canvasItems.map(\.y).max() ?? 480) + 220
    }

    /// Canvas coordinates are persisted at the reference type size. Scale the
    /// whole spatial system together so larger text does not outgrow fixed
    /// cards or collapse the distance between them.
    private var canvasScale: CGFloat {
        max(1, grid.bodySize / DS.bodyPt)
    }

    private func moveCanvasItem(
        _ id: String, by delta: CGSize, in work: ProductWorkDetail
    ) {
        guard !isSavingCanvas, canvasSaveState != .readOnly,
              let index = canvasItems.firstIndex(where: { $0.id == id }) else {
            return
        }
        canvasItems[index].x = min(1600, max(
            0, canvasItems[index].x + Int(delta.width.rounded())))
        canvasItems[index].y = min(1600, max(
            0, canvasItems[index].y + Int(delta.height.rounded())))
        selectedCanvasID = id
        Task { await saveCanvas(work, view: .canvas) }
    }

    private func saveCanvas(
        _ work: ProductWorkDetail, view: ProductWorkView
    ) async {
        guard !isSavingCanvas else { return }
        if let editingCanvasNoteID,
           let index = canvasItems.firstIndex(where: { $0.id == editingCanvasNoteID }) {
            canvasItems[index].note = String(canvasNoteDraft.prefix(500))
        }
        guard let client = settings.makeClient() else {
            canvasSaveState = .unsaved("Not saved. Connect to Agent OS.")
            return
        }
        isSavingCanvas = true
        canvasSaveState = .saving
        defer { isSavingCanvas = false }
        do {
            let updated = try await client.reviseProductCanvas(
                workID: work.workId,
                baseRevisionDigest: work.revision.digest,
                canvas: ProductWorkCanvas(
                    view: view == .canvas ? "canvas" : "note",
                    items: canvasItems))
            content = .loaded(updated)
            canvasItems = seededCanvasItems(updated)
            canvasSaveState = .saved(updated.revision.number)
            editingCanvasNoteID = nil
        } catch let error as APIError
        where error.httpStatus == 409 && error.code == "work.read_only" {
            canvasItems = seededCanvasItems(work)
            canvasSaveState = .readOnly
        } catch let error as APIError where error.httpStatus == 409 {
            canvasSaveState = .conflict
        } catch {
            canvasSaveState = .unsaved(productErrorMessage(error))
        }
    }

    private static func workContentKey(_ value: String) -> String {
        value.split(whereSeparator: \.isWhitespace)
            .joined(separator: " ")
            .lowercased()
    }

    private static func isRedundantMetadata(
        _ section: ProductWorkSection, work: ProductWorkDetail
    ) -> Bool {
        let heading = workContentKey(section.heading)
            .replacingOccurrences(of: "’", with: "'")
        let body = workContentKey(section.body ?? "")
        let hasNoItems = (section.items ?? []).isEmpty
        if heading == "what we're working on" {
            return body == workContentKey(work.title) && hasNoItems
        }
        if heading == "where" && hasNoItems {
            let locations = [work.repository.slug, work.repository.root]
                .compactMap { $0 }
                .map(workContentKey)
            return locations.contains(body)
        }
        return false
    }

    private func load() async {
        guard let client = settings.makeClient() else {
            content = .failed("Add a server and token in Operator settings.")
            return
        }
        do {
            let detail: ProductWorkDetail = try await client.get(
                "work/\(workID)", namespace: .product)
            canvasItems = seededCanvasItems(detail)
            #if DEBUG
            if UserDefaults.standard.bool(
                forKey: "agentos-clear-work-note-draft"
            ) {
                clearPreservedNoteDraft(for: detail)
            }
            #endif
            let savedDraft = UserDefaults.standard.string(
                forKey: noteDraftKey(for: detail))
            noteDraft = savedDraft ?? detail.content.draftQuestion
            noteSaveState = noteDraft == detail.content.draftQuestion
                ? .available : .unsaved
            selectedView = detail.content.canvas.view == "canvas" ? .canvas : .note
            #if DEBUG
            if UserDefaults.standard.string(forKey: "agentos-work-canvas") != nil {
                selectedView = .canvas
            }
            #endif
            selectedCanvasID = canvasCards(detail).first?.id
            canvasSaveState = .available
            suggestionActionState = .available
            isUpdatingSuggestion = false
            if case .loaded(let prior) = content,
               prior.revision.digest != detail.revision.digest {
                handoffIdempotencyKey = UUID().uuidString
            }
            handoffError = nil
            content = .loaded(detail)
            #if DEBUG
            if UserDefaults.standard.string(forKey: "agentos-canvas-move") != nil,
               let first = selectedCanvasID {
                moveCanvasItem(first, by: CGSize(width: 0, height: -80),
                               in: detail)
            }
            #endif
        } catch {
            content = .failed(productErrorMessage(error))
        }
    }
}

private enum ProductWorkView: String, CaseIterable, Identifiable {
    case note = "Note"
    case canvas = "Canvas"
    var id: Self { self }
}

private enum ProductCanvasSaveState: Equatable {
    case available
    case saving
    case saved(Int)
    case unsaved(String)
    case conflict
    case readOnly
}

private enum ProductNoteSaveState: Equatable {
    case available
    case unsaved
    case saving
    case saved(Int)
    case conflict
    case readOnly
    case failed(String)
}

private enum ProductSuggestionActionState: Equatable {
    case available
    case accepting
    case accepted
    case undoing
    case conflict
    case readOnly
    case failed(String)
}

private struct ProductCanvasCard: Identifiable {
    var id: String
    var index: Int
    var heading: String
    var body: String
    var note: String? = nil
}

private struct ProductCanvasNote: View {
    let note: String?

    var body: some View {
        if let note, !note.isEmpty {
            Text(note)
                .font(DSType.narrative.font)
                .foregroundStyle(DS.ink)
                .fixedSize(horizontal: false, vertical: true)
        }
    }
}

private struct ProductCanvasReviewCard: View {
    let card: ProductCanvasCard

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(card.heading)
                .font(.headline)
                .foregroundStyle(DS.ink)
            ProductCanvasNote(note: card.note)
            if !card.body.isEmpty {
                Text(card.body)
                    .font(.body)
                    .foregroundStyle(DS.inkDim)
                    .fixedSize(horizontal: false, vertical: true)
                    .textSelection(.enabled)
            }
        }
        .padding(18)
        .frame(maxWidth: .infinity, minHeight: 120, alignment: .topLeading)
        .background(DS.surface, in: RoundedRectangle(cornerRadius: 16))
        .overlay {
            RoundedRectangle(cornerRadius: 16)
                .stroke(DS.line, lineWidth: 1)
        }
        .accessibilityElement(children: .combine)
    }
}

private struct ProductCanvasSectionCard: View {
    let card: ProductCanvasCard
    let position: CGPoint
    let scale: CGFloat
    let isSelected: Bool
    let isReadOnly: Bool
    let select: () -> Void
    let editNote: () -> Void
    let isSaving: Bool
    let move: (CGSize) -> Void
    @GestureState private var drag = CGSize.zero

    var body: some View {
        VStack(alignment: .leading, spacing: (card.note?.isEmpty == false ? 6 : 10) * scale) {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(card.heading)
                    .font(.headline)
                    .foregroundStyle(DS.ink)
                    .lineLimit(card.note?.isEmpty == false ? 1 : 2)
                Spacer(minLength: 0)
                if isSelected {
                    Label("Selected", systemImage: "checkmark.circle.fill")
                        .labelStyle(.iconOnly)
                        .foregroundStyle(DS.green)
                        .accessibilityLabel("Selected")
                }
            }
            if !card.body.isEmpty {
                Text(card.body)
                    .font(.body)
                    .foregroundStyle(DS.inkDim)
                    .lineLimit(card.note?.isEmpty == false ? 1 : 6)
                    .multilineTextAlignment(.leading)
            }
            ProductCanvasNote(note: card.note)
                .lineLimit(2)
            Spacer(minLength: 0)
            if isReadOnly {
                Label("Read-only", systemImage: "lock")
                    .font(.caption)
                    .foregroundStyle(DS.inkDim)
            } else {
                Label("Drag to arrange", systemImage: "arrow.up.and.down.and.arrow.left.and.right")
                    .font(.caption)
                    .foregroundStyle(DS.inkDim)
            }
        }
        .padding(18 * scale)
        .frame(width: 288 * scale, height: 180 * scale, alignment: .leading)
        .background(
            DS.surface,
            in: RoundedRectangle(cornerRadius: 16 * scale))
        .overlay {
            RoundedRectangle(cornerRadius: 16 * scale)
                .stroke(isSelected ? DS.green : DS.line,
                        lineWidth: isSelected ? 3 : 1)
        }
        .contentShape(RoundedRectangle(cornerRadius: 16 * scale))
        .offset(
            x: position.x * scale + drag.width,
            y: position.y * scale + drag.height)
        .hoverEffect(.lift)
        .contextMenu {
            if !isReadOnly {
                Button("Move left") { move(CGSize(width: -20, height: 0)) }
                    .accessibilityIdentifier("canvas-context-move-left")
                Button("Move up") { move(CGSize(width: 0, height: -20)) }
                    .accessibilityIdentifier("canvas-context-move-up")
                Button("Move down") { move(CGSize(width: 0, height: 20)) }
                    .accessibilityIdentifier("canvas-context-move-down")
                Button("Move right") { move(CGSize(width: 20, height: 0)) }
                    .accessibilityIdentifier("canvas-context-move-right")
            }
            Button(card.note?.isEmpty == false ? "Edit note" : "Add note", action: editNote)
                .disabled(isReadOnly)
        }
        .disabled(isSaving)
        .onTapGesture(perform: select)
        .highPriorityGesture(
            DragGesture(minimumDistance: 3)
                .updating($drag) { value, state, _ in
                    if !isReadOnly { state = value.translation }
                }
                .onEnded { value in
                    guard !isReadOnly else { return }
                    select()
                    move(CGSize(
                        width: value.translation.width / scale,
                        height: value.translation.height / scale))
                }
        )
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier("canvas-section-\(card.id)")
        .accessibilityLabel([card.heading, card.note].compactMap { $0 }.joined(separator: ". "))
        .accessibilityHint(
            isReadOnly
                ? "Canvas section. This Work is read-only."
                : "Canvas section. Select it to use the move controls.")
    }
}

private struct ProductAccessibleCanvasCard: View {
    let card: ProductCanvasCard
    let position: CGPoint
    let isSelected: Bool
    let isReadOnly: Bool
    let select: () -> Void

    var body: some View {
        Button(action: select) {
            VStack(alignment: .leading, spacing: 12) {
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    Text(card.heading)
                        .font(DSType.question.font)
                        .foregroundStyle(DS.ink)
                        .multilineTextAlignment(.leading)
                    Spacer(minLength: 0)
                    if isSelected {
                        Image(systemName: "checkmark.circle.fill")
                            .foregroundStyle(DS.green)
                            .accessibilityHidden(true)
                    }
                }
                if !card.body.isEmpty {
                    Text(card.body)
                        .font(DSType.narrative.font)
                        .foregroundStyle(DS.inkDim)
                        .multilineTextAlignment(.leading)
                        .fixedSize(horizontal: false, vertical: true)
                }
                ProductCanvasNote(note: card.note)
                Label(
                    "Canvas position \(Int(position.x)), \(Int(position.y))",
                    systemImage: isReadOnly
                        ? "lock" : "arrow.up.and.down.and.arrow.left.and.right")
                    .font(DSType.caption.font)
                    .foregroundStyle(DS.inkDim)
            }
            .padding(18)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(DS.surface, in: RoundedRectangle(cornerRadius: 16))
            .overlay {
                RoundedRectangle(cornerRadius: 16)
                    .stroke(isSelected ? DS.green : DS.line,
                            lineWidth: isSelected ? 3 : 1)
            }
            .contentShape(RoundedRectangle(cornerRadius: 16))
        }
        .buttonStyle(.plain)
        .accessibilityLabel([card.heading, card.note].compactMap { $0 }.joined(separator: ". "))
        .accessibilityValue(
            "Canvas position \(Int(position.x)), \(Int(position.y))")
        .accessibilityHint(
            isReadOnly
                ? "Canvas section. This Work is read-only."
                : "Select it to use the move controls.")
    }
}

private struct ProductWorkRow: View {
    @Environment(\.dynamicTypeSize) private var typeSize
    let work: ProductWork

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(work.title)
                .font(.title3)
                .foregroundStyle(DS.ink)
                .lineLimit(typeSize.isAccessibilitySize ? nil : 3)
            if typeSize.isAccessibilitySize {
                VStack(alignment: .leading, spacing: 5) {
                    ProductStateLabel(label: work.statusLabel)
                    if let slug = work.repository.slug, !slug.isEmpty {
                        Text(slug).font(.caption).foregroundStyle(DS.inkDim)
                    }
                    if let stamp = work.updatedAt,
                       let relative = Format.relative(stamp) {
                        Text(relative).font(.caption).foregroundStyle(DS.inkDim)
                    }
                }
            } else {
                HStack(spacing: 8) {
                    ProductStateLabel(label: work.statusLabel)
                    if let slug = work.repository.slug, !slug.isEmpty {
                        Text(slug).font(DSType.caption.font).foregroundStyle(DS.inkDim)
                    }
                    Spacer(minLength: 0)
                    if let stamp = work.updatedAt,
                       let relative = Format.relative(stamp) {
                        Text(relative).font(DSType.caption.font).foregroundStyle(DS.inkDim)
                    }
                }
            }
        }
        .padding(.vertical, 8)
        .accessibilityElement(children: .combine)
    }
}

/// The payload-driven attention card: Action, Reason, If you do nothing,
/// Recommendation, and Affected goal from the decoded server contract, with
/// legal controls that navigate to the owning Build — never a direct
/// approval, answer, resume, defer, or revise effect from this card.
private struct ProductAttentionCard: View {
    let attention: NotificationPayload
    let buildID: String

    private var accessibilitySummary: String {
        "Needs you. \(attention.action). Reason: \(attention.reason). "
            + "If you do nothing: \(attention.consequence). "
            + "Recommendation: \(attention.recommendation). "
            + "Affected goal: \(attention.affectedGoal)."
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            VStack(alignment: .leading, spacing: 8) {
                Text("Needs you")
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(DS.amber)
                Text(attention.action)
                    .font(.headline)
                field("Reason", attention.reason)
                field("If you do nothing", attention.consequence)
                field("Recommendation", attention.recommendation)
                field("Affected goal", attention.affectedGoal)
            }
            .accessibilityElement(children: .combine)
            .accessibilityLabel(accessibilitySummary)
            .accessibilityIdentifier("work-attention-card")

            if !attention.legalControlList.isEmpty {
                HStack(spacing: 16) {
                    ForEach(attention.legalControlList, id: \.self) { verb in
                        NavigationLink {
                            ProductBuildDetailView(buildID: buildID)
                        } label: {
                            Text(verb)
                        }
                        .buttonStyle(.borderless)
                        .font(.callout.weight(.semibold))
                        .foregroundStyle(DS.amber)
                        .accessibilityLabel(verb)
                        .accessibilityHint("Opens the current Build to \(verb.lowercased())")
                    }
                }
            }
        }
        .padding(12)
        .overlay(alignment: .leading) {
            Rectangle().fill(DS.amber).frame(width: 3)
        }
        .accessibilityElement(children: .contain)
    }

    @ViewBuilder
    private func field(_ label: String, _ value: String) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(label)
                .font(.caption.weight(.semibold))
                .foregroundStyle(DS.inkDim)
            Text(value)
                .font(.body)
                .fixedSize(horizontal: false, vertical: true)
        }
    }
}

struct BuildsView: View {
    var showWork: () -> Void = {}

    @Environment(SettingsStore.self) private var settings
    @Environment(AppStore.self) private var store
    @Environment(\.horizontalSizeClass) private var horizontalSizeClass
    @State private var content: ProductLoad<[ProductBuild]> = .loading
    @State private var showOperator = false
    @State private var showOperations = false
    @State private var proofBuildID: String?
    @State private var selectedBuildID: String?
    /// Decision ids that no longer resolve to an open Decision — presented
    /// from BuildsView so the existing empty state is the landing surface.
    @State private var orphanDecisionTarget: ProductDecisionTarget?
    @State private var query = ""
    @State private var listScope: BuildListScope = .all
    @State private var buildNextCursor: String?
    @State private var isLoadingOlderBuilds = false
    @State private var olderBuildsError: String?

    var body: some View {
        Group {
            if horizontalSizeClass == .regular {
                regularWorkspace
            } else {
                compactWorkspace
            }
        }
        .task {
            if horizontalSizeClass == .regular { listScope = .needsYou }
            await load()
            #if DEBUG
            if UserDefaults.standard.string(forKey: "agentos-load-older") == "builds" {
                await loadOlderBuilds()
            }
            if let buildID = UserDefaults.standard.string(forKey: "agentos-build"),
               buildID != "list" {
                open(buildID)
            }
            #endif
        }
        .onChange(of: store.arrival, initial: true) { _, arrival in
            switch arrival {
            case .mission(let buildID):
                open(buildID)
            case .decision(let decisionID):
                Task { await routeDecisionArrival(decisionID) }
            case .node:
                showOperations = true
            case nil:
                break
            }
        }
        .onChange(of: horizontalSizeClass) { _, sizeClass in
            if sizeClass == .regular { listScope = .needsYou }
            guard let current = selectedBuildID ?? proofBuildID else { return }
            if sizeClass == .regular {
                selectedBuildID = current
                proofBuildID = nil
            } else {
                proofBuildID = current
                selectedBuildID = nil
            }
        }
        .onChange(of: listScope) { _, scope in
            guard scope == .needsYou else { return }
            selectedBuildID = filtered(loadedBuilds, scope: .needsYou).first?.id
        }
        .sheet(isPresented: $showOperator) { OperatorHubView() }
        .sheet(isPresented: $showOperations) { WorkView() }
        .sheet(item: $orphanDecisionTarget) { target in
            ProductDecisionReviewView(decisionID: target.id)
        }
    }

    private var compactWorkspace: some View {
        NavigationStack {
            compactCollection
            .background(DS.bg)
            .navigationTitle("Builds")
            .toolbar { operatorToolbar }
            .searchable(text: $query, prompt: "Search Builds")
            .refreshable { await load() }
            .navigationDestination(item: $proofBuildID) { buildID in
                ProductBuildDetailView(buildID: buildID)
            }
        }
    }

    private var regularWorkspace: some View {
        NavigationSplitView {
            NavigationStack {
                VStack(spacing: 0) {
                    Picker("Builds shown", selection: $listScope) {
                        ForEach(BuildListScope.allCases) { scope in
                            Text(scope.label).tag(scope)
                        }
                    }
                    .pickerStyle(.segmented)
                    .padding(.horizontal)
                    .padding(.vertical, 10)
                    .accessibilityHint(
                        "Needs You shows only Builds waiting for your decision or recovery action.")
                    regularCollection
                }
                    .background(DS.bg)
                    .navigationTitle("Builds")
                    .navigationBarTitleDisplayMode(.inline)
                    .toolbarVisibility(.visible, for: .navigationBar)
                    .toolbar { operatorToolbar }
                    .searchable(text: $query, prompt: "Search Builds")
                    .refreshable { await load() }
                    .navigationSplitViewColumnWidth(min: 320, ideal: 400, max: 480)
            }
        } detail: {
            NavigationStack {
                Group {
                    if let selectedBuildID {
                        ProductBuildDetailView(buildID: selectedBuildID)
                    } else {
                        ContentUnavailableView(
                            "Select a Build",
                            systemImage: "shippingbox",
                            description: Text(
                                "Choose a Build to review its progress, proof, and next action."))
                    }
                }
                .background(DS.bg)
            }
        }
        .navigationSplitViewStyle(.balanced)
    }

    @ToolbarContentBuilder
    private var operatorToolbar: some ToolbarContent {
        ToolbarItem(placement: .topBarTrailing) {
            Button { showOperator = true } label: {
                Image(systemName: "ellipsis.circle")
            }
            .accessibilityLabel("Open Operator tools")
        }
    }

    @ViewBuilder
    private var compactCollection: some View {
        switch content {
        case .loading:
            ProgressView("Loading Builds…")
        case .failed(let message):
            ProductFailureView(title: "Builds unavailable", message: message) {
                content = .loading
                await load()
            }
        case .loaded(let items) where items.isEmpty:
            emptyBuildsView
        case .loaded(let items):
            let visible = filtered(items, scope: .all)
            if visible.isEmpty {
                ContentUnavailableView.search(text: query)
            } else {
                List {
                    ForEach(visible) { build in
                        NavigationLink {
                            ProductBuildDetailView(buildID: build.id)
                        } label: {
                            ProductBuildRow(build: build)
                        }
                    }
                    buildPaginationSection
                }
                .listStyle(.plain)
            }
        }
    }

    @ViewBuilder
    private var regularCollection: some View {
        switch content {
        case .loading:
            ProgressView("Loading Builds…")
        case .failed(let message):
            ProductFailureView(title: "Builds unavailable", message: message) {
                content = .loading
                await load()
            }
        case .loaded(let items) where items.isEmpty:
            emptyBuildsView
        case .loaded(let items):
            let visible = filtered(items, scope: listScope)
            if visible.isEmpty {
                if !query.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                    ContentUnavailableView.search(text: query)
                } else if listScope == .needsYou {
                    ContentUnavailableView {
                        Label("Nothing needs you", systemImage: "checkmark.circle")
                    } description: {
                        Text("No Build is waiting for a decision or recovery action.")
                    } actions: {
                        Button("Show all Builds") { listScope = .all }
                    }
                }
            } else {
                List(selection: $selectedBuildID) {
                    ForEach(visible) { build in
                        ProductBuildRow(build: build, isSidebar: true)
                            .tag(build.id)
                    }
                    buildPaginationSection
                }
                .listStyle(.sidebar)
            }
        }
    }

    private var emptyBuildsView: some View {
        ContentUnavailableView {
            Label("No Builds yet", systemImage: "shippingbox")
        } description: {
            Text("Builds are created from Work when it is ready to run.")
        } actions: {
            Button("View Work", action: showWork)
        }
    }

    private func load() async {
        guard let client = settings.makeClient() else {
            content = .failed("Add a server and token in Operator settings.")
            return
        }
        do {
            let page: ProductBuildPage = try await client.get(
                "builds", namespace: .product)
            content = .loaded(page.builds)
            buildNextCursor = page.pagination.nextCursor
            olderBuildsError = nil
            if horizontalSizeClass == .regular, selectedBuildID == nil {
                selectedBuildID = filtered(
                    page.builds, scope: listScope).first?.id
                    ?? page.builds.first?.id
            }
        } catch {
            content = .failed(productErrorMessage(error))
        }
    }

    @ViewBuilder
    private var buildPaginationSection: some View {
        if buildNextCursor != nil || olderBuildsError != nil {
            Section {
                if buildNextCursor != nil {
                    Button {
                        Task { await loadOlderBuilds() }
                    } label: {
                        Label(
                            isLoadingOlderBuilds
                                ? "Loading older Builds…" : "Load older Builds",
                            systemImage: isLoadingOlderBuilds ? "hourglass" : "arrow.down")
                    }
                    .disabled(isLoadingOlderBuilds)
                }
                if let olderBuildsError {
                    Text(olderBuildsError)
                        .font(.callout)
                        .foregroundStyle(DS.red)
                }
            }
        }
    }

    private func loadOlderBuilds() async {
        guard !isLoadingOlderBuilds, let cursor = buildNextCursor,
              case .loaded(let current) = content,
              let client = settings.makeClient() else { return }
        isLoadingOlderBuilds = true
        olderBuildsError = nil
        defer { isLoadingOlderBuilds = false }
        do {
            let page: ProductBuildPage = try await client.get(
                "builds", namespace: .product, query: ["cursor": cursor])
            let known = Set(current.map(\.id))
            content = .loaded(current + page.builds.filter { !known.contains($0.id) })
            buildNextCursor = page.pagination.nextCursor
        } catch {
            olderBuildsError = productErrorMessage(error)
        }
    }

    private var loadedBuilds: [ProductBuild] {
        if case .loaded(let items) = content { return items }
        return []
    }

    private func filtered(
        _ items: [ProductBuild], scope: BuildListScope
    ) -> [ProductBuild] {
        let scoped = scope == .needsYou ? items.filter(\.needsYou) : items
        let needle = query.trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
        guard !needle.isEmpty else { return scoped }
        return scoped.filter { build in
            [build.title, build.state, build.stateDetail,
             build.repository.slug, build.repository.root]
                .compactMap { $0 }
                .joined(separator: " ")
                .lowercased()
                .contains(needle)
        }
    }

    private func open(_ buildID: String) {
        if horizontalSizeClass == .regular {
            selectedBuildID = buildID
        } else {
            proofBuildID = buildID
        }
    }

    /// Route agentos://decision/<id> to the owning Build's review sheet, or
    /// to the explicit stale empty state when the decision is no longer open.
    @MainActor
    private func routeDecisionArrival(_ decisionID: String) async {
        // Consume first so the same arrival cannot re-fire this handler, while
        // a later identical openURL still assigns a fresh non-nil value.
        store.arrival = nil

        // Warm-start: drop competing sheets before the new target lands.
        showOperations = false
        showOperator = false
        orphanDecisionTarget = nil

        await store.refreshDecisions()

        if let decision = store.decisions.first(where: { $0.id == decisionID }),
           let missionID = decision.missionId, !missionID.isEmpty {
            // Ensure ProductBuildDetailView sees a non-nil change even when
            // re-targeting the same decision id after a prior consume.
            if store.pendingReviewDecisionID == decisionID {
                store.pendingReviewDecisionID = nil
            }
            store.pendingReviewDecisionID = decisionID
            open(missionID)
            return
        }

        // Stale / no longer open: clear navigation so the orphan sheet is the
        // sole decision surface, then present the existing empty state.
        store.pendingReviewDecisionID = nil
        proofBuildID = nil
        selectedBuildID = nil
        orphanDecisionTarget = ProductDecisionTarget(id: decisionID)
    }
}

private struct ProductBuildDetailView: View {
    private enum NotificationState: Equatable {
        case hidden
        case offer
        case denied
        case registering
        case enabled
        case failed(String)
    }

    @Environment(SettingsStore.self) private var settings
    @Environment(AppStore.self) private var store
    @Environment(\.dynamicTypeSize) private var typeSize
    let buildID: String
    @State private var content: ProductLoad<ProductBuildDetail> = .loading
    @State private var notificationState: NotificationState = .hidden
    @State private var decisionTarget: ProductDecisionTarget?
    @State private var showIntentTrace = false
    @State private var detailSessionID = UUID()
    @State private var recoveryInFlight = false
    @State private var recoveryMessage: String?

    var body: some View {
        Group {
            switch content {
            case .loading:
                ProgressView("Loading Build…")
            case .failed(let message):
                ProductFailureView(title: "Build unavailable", message: message) {
                    content = .loading
                    await load()
                }
            case .loaded(let build):
                detail(build)
            }
        }
        .background(DS.bg)
        .navigationTitle("Build")
        .navigationBarTitleDisplayMode(.inline)
        .refreshable { await load() }
        .task(id: buildID) {
            await load()
            await refreshNotificationState()
            presentPendingDecisionIfNeeded()
            #if DEBUG
            if UserDefaults.standard.string(
                forKey: "agentos-notification-state") == "denied" {
                notificationState = .denied
            }
            if UserDefaults.standard.string(
                forKey: "agentos-notification-state") == "registration-failed" {
                notificationState = .failed(
                    "This device couldn’t register with Apple for notifications. Try again.")
            }
            // Simulator proof captures may still inject a review target when
            // no production deep-link arrival is in flight.
            if decisionTarget == nil,
               let decisionID = UserDefaults.standard.string(
                forKey: "agentos-review-decision") {
                decisionTarget = ProductDecisionTarget(id: decisionID)
            }
            if UserDefaults.standard.string(
                forKey: "agentos-intent-trace") != nil,
               case .loaded(let build) = content,
               build.intentTrace != nil {
                showIntentTrace = true
            }
            #endif
            try? await Task.sleep(for: .milliseconds(100))
            detailSessionID = UUID()
        }
        .onChange(of: store.pendingReviewDecisionID, initial: true) { _, _ in
            presentPendingDecisionIfNeeded()
        }
        .onChange(of: settings.pushRegistrationStatus) { _, _ in
            Task { await refreshNotificationState(startIfNeeded: false) }
        }
        .sheet(item: $decisionTarget, onDismiss: {
            Task { await load() }
        }) { target in
            ProductDecisionReviewView(decisionID: target.id)
        }
        .navigationDestination(isPresented: $showIntentTrace) {
            if case .loaded(let build) = content,
               let trace = build.intentTrace {
                ProductIntentTraceView(trace: trace, onConfirmed: { await load() })
            } else {
                ContentUnavailableView(
                    "Intent trace unavailable",
                    systemImage: "link.badge.plus",
                    description: Text("Reload the Build and try again."))
            }
        }
    }

    private func detail(_ build: ProductBuildDetail) -> some View {
        List {
            if typeSize.isAccessibilitySize, let action = build.currentAction {
                needsYouSection(action)
                buildSummarySection(build)
            } else {
                buildSummarySection(build)
                if let action = build.currentAction {
                    needsYouSection(action)
                }
            }

            if build.currentAction != nil && notificationState != .hidden {
                Section("Stay informed") {
                    switch notificationState {
                    case .offer:
                        Text("Get an alert when a Build needs a decision, review, or recovery.")
                            .font(.callout)
                            .foregroundStyle(DS.inkDim)
                        Button("Enable decision notifications") {
                            Task { await enableDecisionNotifications() }
                        }
                    case .denied:
                        Text("Decision notifications are off for Agent OS.")
                            .font(.callout)
                            .foregroundStyle(DS.inkDim)
                        Button("Open Notification Settings") {
                            openNotificationSettings()
                        }
                    case .registering:
                        HStack(spacing: 10) {
                            ProgressView()
                            Text("Finishing notification setup…")
                        }
                        .font(.callout)
                        .foregroundStyle(DS.inkDim)
                    case .enabled:
                        Label("Decision notifications are ready on this device.",
                              systemImage: "checkmark.circle.fill")
                            .font(.callout)
                            .foregroundStyle(DS.green)
                    case .failed(let message):
                        Text(message)
                            .font(.callout)
                            .foregroundStyle(DS.red)
                        Button("Try Again") {
                            Task { await enableDecisionNotifications() }
                        }
                    case .hidden:
                        EmptyView()
                    }
                }
            }

            if build.state == "Couldn’t finish",
               let recovery = build.recovery,
               hasRecovery(recovery) {
                recoverySection(recovery, sourceWork: build.sourceWork)
            }

            if let action = build.resultAction,
               action.kind == "open_delivered_change",
               let url = URL(string: action.url) {
                Section("Result") {
                    if let delivered = build.outcomeReceipt?.delivered,
                       !delivered.isEmpty {
                        Text(delivered).font(.body)
                    }
                    Link(destination: url) {
                        Label(action.label, systemImage: "arrow.up.right.square")
                            .font(.body.weight(.semibold))
                    }
                        .accessibilityHint("Opens the delivered change for review")
                }
            }

            if build.resultAction == nil,
               let delivered = build.outcomeReceipt?.delivered,
               !delivered.isEmpty {
                Section("Result") {
                    Text(delivered).font(.body)
                }
            }

            if let requested = build.proofSpine.first(where: {
                $0.key == "requested_outcome"
            }), let summary = requested.summary, !summary.isEmpty {
                Section("Requested outcome") {
                    Text(summary)
                        .font(.body)
                        .foregroundStyle(DS.ink)
                        .lineLimit(typeSize.isAccessibilitySize ? nil : 5)
                        .fixedSize(horizontal: false, vertical: true)
                    if !typeSize.isAccessibilitySize {
                        NavigationLink("Read full outcome") {
                            ProductLongTextView(
                                title: "Requested outcome", text: summary)
                        }
                    }
                }
            }

            if let trace = build.intentTrace {
                Section("Intent trace") {
                    VStack(alignment: .leading, spacing: 8) {
                        Label(
                            trace.criteria.isEmpty
                                ? "No acceptance criteria recorded"
                                : "\(trace.criteria.count) acceptance "
                                  + (trace.criteria.count == 1 ? "criterion" : "criteria"),
                            systemImage: trace.status == "complete"
                                ? "checkmark.seal.fill" : "link.badge.plus")
                            .font(.headline)
                            .foregroundStyle(
                                trace.status == "complete" ? DS.green : DS.ink)
                        Text(intentTraceSummary(trace))
                            .font(.callout)
                            .foregroundStyle(DS.inkDim)
                    }
                    NavigationLink("Review intent trace") {
                        ProductIntentTraceView(trace: trace, onConfirmed: { await load() })
                    }
                    .accessibilityHint(
                        "Shows acceptance criteria, recorded interpretation, evidence, and missing links")
                }
            }

            if !build.chronology.isEmpty {
                Section("Progress") {
                    ForEach(build.chronology) { milestone in
                        VStack(alignment: .leading, spacing: 4) {
                            HStack(alignment: .firstTextBaseline) {
                                Text(milestone.label).font(.headline)
                                Spacer(minLength: 8)
                                if let at = milestone.at,
                                   let relative = Format.relative(at) {
                                    Text(relative)
                                        .font(.caption)
                                        .foregroundStyle(DS.inkDim)
                                }
                            }
                            Text(milestone.detail)
                                .font(.callout)
                                .foregroundStyle(DS.inkDim)
                        }
                        .accessibilityElement(children: .combine)
                    }
                }
            }

            let proof = build.proofSpine.filter { $0.key != "requested_outcome" }
            if !proof.isEmpty {
                Section("Proof") {
                    ForEach(proof) { step in
                        ProductProofRow(step: step)
                    }
                }
            }

            if build.state != "Couldn’t finish",
               let recovery = build.recovery,
               hasRecovery(recovery) {
                recoverySection(recovery, sourceWork: nil)
            }
        }
        .listStyle(.insetGrouped)
        .defaultScrollAnchor(.top)
        // A new detail session must not inherit another Build's restored List
        // offset. The stable per-session identity still preserves position
        // when this same Build refreshes in place.
        .id("\(detailSessionID.uuidString)-\(build.id)")
    }

    @ViewBuilder
    private func buildSummarySection(_ build: ProductBuildDetail) -> some View {
        Section {
            VStack(alignment: .leading, spacing: 10) {
                Text(build.title)
                    .font(.title3.weight(.semibold))
                    .foregroundStyle(DS.ink)
                    .lineLimit(typeSize.isAccessibilitySize ? nil : 4)
                ProductStateLabel(label: build.state)
                Text(build.stateDetail)
                    .font(.body)
                    .foregroundStyle(DS.inkDim)
                if let slug = build.repository.slug, !slug.isEmpty {
                    Label(slug, systemImage: "folder")
                        .font(.caption)
                        .foregroundStyle(DS.inkDim)
                }
            }
            .padding(.vertical, 6)
            .accessibilityElement(children: .combine)
        }
    }

    @ViewBuilder
    private func needsYouSection(_ action: ProductBuildAction) -> some View {
        Section("Needs you") {
            VStack(alignment: .leading, spacing: 8) {
                Text(action.title).font(.headline)
                if let question = action.question, !question.isEmpty {
                    Text(question).font(.body)
                }
                if let why = action.whyNow, !why.isEmpty {
                    Text(why).font(.callout).foregroundStyle(DS.inkDim)
                }
            }
            Button("Review decision") {
                decisionTarget = ProductDecisionTarget(id: action.decisionId)
            }
            .font(.body.weight(.semibold))
            .foregroundStyle(DS.amber)
            .accessibilityHint("Opens the available choices and their effects")
        }
    }

    private func intentTraceSummary(_ trace: ProductIntentTrace) -> String {
        if trace.status == "superseded" {
            return "This Build was superseded. Its recorded intent and evidence remain available."
        }
        if trace.status == "complete" {
            return "Required evidence is complete. Open the trace to see how each criterion was checked."
        }
        return "\(trace.missingLinks.count) trace "
            + (trace.missingLinks.count == 1 ? "link is" : "links are")
            + " still missing. Missing evidence is not treated as success."
    }

    private func hasRecovery(_ recovery: ProductRecovery) -> Bool {
        recovery.explanation != nil
            || recovery.reason?.isEmpty == false || recovery.hint?.isEmpty == false
    }

    @ViewBuilder
    private func recoverySection(
        _ recovery: ProductRecovery, sourceWork: ProductBuildSourceWork?
    ) -> some View {
        Section("Recovery") {
            if let explanation = recovery.explanation {
                recoveryLine("What happened", explanation.whatHappened)
                recoveryLine("What is safe", explanation.safeWork)
                recoveryLine("Needs attention", explanation.needsAttention)
                recoveryNextAction(recovery, explanation.nextAction)
                recoverySupportDetails(recovery, explanation.diagnostic)
            } else {
                if let reason = recovery.reason, !reason.isEmpty {
                    Text(reason).font(.body)
                }
                if let hint = recovery.hint, !hint.isEmpty {
                    Text(hint).font(.callout).foregroundStyle(DS.inkDim)
                }
            }
            if let workID = sourceWork?.id, !workID.isEmpty {
                NavigationLink {
                    ProductWorkDetailView(workID: workID)
                } label: {
                    Label("View source Work", systemImage: "doc.text")
                }
                .accessibilityHint(
                    "Opens the Work that this unsuccessful Build came from")
            }
        }
    }

    private func recoveryLine(
        _ title: String, _ value: String?, font: Font = .body
    ) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(title)
                .font(.caption.weight(.semibold))
                .foregroundStyle(DS.inkDim)
            Text(value.flatMap { $0.isEmpty ? nil : $0 } ?? "Not recorded")
                .font(font)
                .foregroundStyle(DS.ink)
                .fixedSize(horizontal: false, vertical: true)
        }
        .accessibilityElement(children: .combine)
    }

    /// Only the server's eligible recovery action becomes a button. An
    /// uncertain effect (reconcile), a replan, or an unrecorded step stays
    /// text so nothing repeats that the server has not offered.
    @ViewBuilder
    private func recoveryNextAction(
        _ recovery: ProductRecovery, _ next: ProductRecoveryNextAction?
    ) -> some View {
        let label = next?.label ?? "Not recorded"
        if let command = recoveryCommand(recovery, next) {
            Button {
                runRecovery(command)
            } label: {
                recoveryLine("Next action", label, font: .body.weight(.semibold))
            }
            .disabled(recoveryInFlight)
            .accessibilityHint("Asks Agent OS to run this recovery step")
        } else if next?.kind == "decision",
                  let decisionID = next?.decisionId, !decisionID.isEmpty {
            Button {
                decisionTarget = ProductDecisionTarget(id: decisionID)
            } label: {
                recoveryLine("Next action", label, font: .body.weight(.semibold))
            }
            .accessibilityHint("Opens the available choices and their effects")
        } else {
            recoveryLine("Next action", label)
        }
        if let message = recoveryMessage {
            Text(message).font(.callout).foregroundStyle(DS.inkDim)
        }
    }

    private func recoveryCommand(
        _ recovery: ProductRecovery, _ next: ProductRecoveryNextAction?
    ) -> AppStore.MissionCommand? {
        guard next?.kind == "recovery_action", next?.repeatable != false,
              let action = next?.action, action == recovery.action else {
            return nil
        }
        switch action {
        case "retry_run": return .retryRun
        case "retry_pipeline": return .retryPipeline
        case "retry_delivery": return .retryDelivery
        default: return nil
        }
    }

    private func runRecovery(_ command: AppStore.MissionCommand) {
        recoveryInFlight = true
        recoveryMessage = nil
        Task {
            let outcome = await store.missionCommand(buildID, command)
            recoveryInFlight = false
            switch outcome {
            case .ok:
                await load()
            case .info(let message), .needsOverride(let message),
                 .failed(let message):
                recoveryMessage = message
            }
        }
    }

    private func recoverySupportDetails(
        _ recovery: ProductRecovery, _ diagnostic: ProductRecoveryDiagnostic?
    ) -> some View {
        DisclosureGroup("Details for support") {
            recoveryLine("Code", diagnostic?.code, font: .callout)
            recoveryLine("Recorded reason",
                         diagnostic?.recordedReason ?? recovery.reason, font: .callout)
            recoveryLine("Recovery action",
                         diagnostic?.recoveryAction ?? recovery.action, font: .callout)
            if let hint = recovery.hint, !hint.isEmpty {
                recoveryLine("Recovery hint", hint, font: .callout)
            }
            ForEach(diagnostic?.evidence ?? []) { item in
                if let raw = item.url, let url = URL(string: raw),
                   ["http", "https"].contains(url.scheme?.lowercased() ?? "") {
                    Link(item.label ?? raw, destination: url)
                } else {
                    recoveryLine(item.label ?? "Evidence",
                                 item.reference ?? item.url, font: .callout)
                }
            }
        }
    }

    /// Production deep-link path: when the store holds a pending decision for
    /// this Build (or any pending id while this detail is visible after open),
    /// present the real review sheet and consume the pending value.
    private func presentPendingDecisionIfNeeded() {
        guard let decisionID = store.pendingReviewDecisionID,
              !decisionID.isEmpty else {
            return
        }
        // Only the Build that open(_:) selected should claim the pending id.
        // When the decision names a missionId, match it; otherwise accept on
        // the visible detail (stale path never sets pending).
        if let missionID = store.decisions.first(where: { $0.id == decisionID })?
            .missionId,
           !missionID.isEmpty,
           missionID != buildID {
            return
        }
        decisionTarget = ProductDecisionTarget(id: decisionID)
        store.pendingReviewDecisionID = nil
    }

    private func load() async {
        guard let client = settings.makeClient() else {
            content = .failed("Add a server and token in Operator settings.")
            return
        }
        do {
            let detail: ProductBuildDetail = try await client.get(
                "builds/\(buildID)", namespace: .product)
            content = .loaded(detail)
        } catch {
            content = .failed(productErrorMessage(error))
        }
    }

    private func enableDecisionNotifications() async {
        do {
            let granted = try await UNUserNotificationCenter.current()
                .requestAuthorization(options: [.alert, .badge, .sound])
            if granted {
                settings.pushRegistrationStatus = .registering
                UIApplication.shared.registerForRemoteNotifications()
                notificationState = .registering
            } else {
                notificationState = .denied
            }
        } catch {
            notificationState = .failed(
                "Notification permission couldn’t be updated. Try again.")
        }
    }

    private func refreshNotificationState(startIfNeeded: Bool = true) async {
        guard PushRegistration.isEnabledInBundle else {
            notificationState = .hidden
            return
        }
        let status = await UNUserNotificationCenter.current()
            .notificationSettings().authorizationStatus
        switch status {
        case .notDetermined:
            notificationState = .offer
        case .denied:
            notificationState = .denied
        case .authorized, .provisional, .ephemeral:
            switch settings.pushRegistrationStatus {
            case .idle:
                notificationState = .registering
                if startIfNeeded {
                    settings.pushRegistrationStatus = .registering
                    UIApplication.shared.registerForRemoteNotifications()
                }
            case .registering:
                notificationState = .registering
            case .ready:
                notificationState = .enabled
            case .failed(let message):
                notificationState = .failed(message)
            }
        @unknown default:
            notificationState = .failed(
                "Notification permission couldn’t be checked. Try again.")
        }
    }

    private func openNotificationSettings() {
        guard let url = URL(
            string: UIApplication.openNotificationSettingsURLString) else { return }
        UIApplication.shared.open(url)
    }
}

private struct ProductIntentTraceView: View {
    @Environment(\.dynamicTypeSize) private var typeSize
    @Environment(SettingsStore.self) private var settings
    let trace: ProductIntentTrace
    var onConfirmed: (() async -> Void)? = nil
    @State private var confirming = false
    @State private var confirmationError: String?
    @State private var followupWorkID: String?
    @State private var creatingFollowup = false
    @State private var followupError: String?
    @State private var followupRequestID = UUID().uuidString

    var body: some View {
        List {
            Section("Result") {
                Text(trace.status == "complete" ? "Required evidence complete" : trace.status.capitalized)
                    .font(.headline)
                if let delivery = trace.delivery {
                    traceValue("Merged", value: claimLabel(delivery["merged"]?.status))
                    traceValue("Deployed", value: claimLabel(delivery["deployed"]?.status))
                }
                if let acceptance = trace.ownerAcceptance {
                    traceValue("Owner acceptance", value: claimLabel(acceptance.status))
                    Text(acceptance.description).font(.callout).foregroundStyle(DS.inkDim)
                    if acceptance.eligible {
                        Button(confirming ? "Recording confirmation…" : acceptance.label) {
                            Task { await confirmResult(acceptance) }
                        }
                        .disabled(confirming)
                        .accessibilityIdentifier("confirm-build-result")
                    }
                    if let confirmationError {
                        Text(confirmationError).foregroundStyle(DS.red)
                        Button("Reload result") {
                            Task { await onConfirmed?(); self.confirmationError = nil }
                        }
                    }
                }
            }
            if let followup = trace.verificationFollowup {
                Section("Outstanding verification") {
                    Text(followup.description)
                    if let followupWorkID {
                        NavigationLink("Open verification follow-up") {
                            ProductWorkDetailView(workID: followupWorkID)
                        }
                    } else {
                        Button(creatingFollowup ? "Creating Work…" : followup.label) {
                            Task { await createVerificationFollowup(followup) }
                        }
                        .disabled(creatingFollowup)
                        .accessibilityIdentifier("create-verification-followup")
                    }
                    if let followupError { Text(followupError).foregroundStyle(DS.red) }
                }
            }
            Section("Recorded interpretation") {
                if let accepted = trace.interpretationDelta.acceptedGoal {
                    traceValue("Accepted Build goal", value: accepted)
                }
                if let source = trace.interpretationDelta.sourceText {
                    traceValue("Recorded source", value: source)
                } else {
                    Text("The original intent text is not linked to this Build.")
                        .foregroundStyle(DS.inkDim)
                }
                Label(deltaLabel, systemImage: deltaSymbol)
                    .foregroundStyle(deltaColor)
                if trace.interpretationDelta.sourceRevision?.status == "superseded" {
                    Text("The recorded source has a newer append-only revision.")
                        .font(.callout)
                        .foregroundStyle(DS.inkDim)
                }
                ForEach(trace.sourceRefs) { reference in
                    if let url = URL(string: reference.nativeDeepLink) {
                        Link(reference.label, destination: url)
                    }
                }
            }

            if trace.criteria.isEmpty {
                Section("Acceptance criteria") {
                    ContentUnavailableView(
                        "No acceptance criteria recorded",
                        systemImage: "list.bullet.clipboard",
                        description: Text(
                            "This Build cannot prove criterion-level coverage without digest-bound success criteria."))
                }
            } else {
                ForEach(trace.criteria) { criterion in
                    Section("Criterion \(criterion.number)") {
                        Text(criterion.criterion)
                            .font(.headline)
                            .textSelection(.enabled)
                        if let proof = criterion.proofRequirement {
                            Text("Required proof: \(proof.label)")
                                .font(.headline)
                            Text(proof.instruction)
                                .foregroundStyle(DS.inkDim)
                        }
                        Label(criterion.label ?? criterionStatus(criterion.status),
                              systemImage: criterionSymbol(criterion.status))
                            .foregroundStyle(criterionColor(criterion.status))
                        Text(criterion.coverageScope == "criterion"
                             ? "Evidence names this exact criterion."
                             : "No current criterion evidence is linked.")
                            .font(.callout)
                            .foregroundStyle(DS.inkDim)

                        DisclosureGroup("Affected files") {
                            tracePaths("Planned paths",
                                       values: criterion.affected.plannedPaths)
                            if criterion.affected.status == "recorded" && criterion.affected.observedFiles.isEmpty {
                                Text("No files changed.")
                            } else {
                                tracePaths("Observed files", values: criterion.affected.observedFiles)
                            }
                        }

                        ForEach(["verification", "review", "outcome"], id: \.self) {
                            key in
                            traceValue(
                                key == "outcome" ? "Criterion result" : key.capitalized,
                                value: claimLabel(criterion.claims[key]?.status))
                        }

                        ForEach(criterion.criterionEvidenceRefs) { reference in
                            if let url = URL(string: reference.nativeDeepLink) {
                                Link(reference.label, destination: url)
                            }
                        }

                        if !criterion.missingLinks.isEmpty {
                            DisclosureGroup("Missing links") {
                                ForEach(criterion.missingLinks, id: \.self) { link in
                                    Label(link,
                                          systemImage: "questionmark.circle")
                                        .foregroundStyle(DS.inkDim)
                                }
                            }
                        }
                    }
                }
            }

            if !trace.missingLinks.isEmpty {
                Section("Trace gaps") {
                    ForEach(trace.missingLinks, id: \.self) { link in
                        Label(link, systemImage: "link.badge.plus")
                            .foregroundStyle(DS.inkDim)
                    }
                    Text("Missing links remain missing; Agent OS does not infer them from activity or narration.")
                        .font(.callout)
                        .foregroundStyle(DS.inkDim)
                }
            }
        }
        .listStyle(.insetGrouped)
        .background(DS.bg)
        .navigationTitle("Intent trace")
        .navigationBarTitleDisplayMode(.inline)
    }

    @ViewBuilder
    private func traceValue(_ label: String, value: String) -> some View {
        if typeSize.isAccessibilitySize {
            VStack(alignment: .leading, spacing: 4) {
                Text(label)
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(DS.inkDim)
                Text(value)
                    .font(.body)
                    .foregroundStyle(DS.ink)
                    .fixedSize(horizontal: false, vertical: true)
                    .textSelection(.enabled)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .accessibilityElement(children: .combine)
        } else {
            LabeledContent(label, value: value)
        }
    }

    private func confirmResult(_ acceptance: ProductOwnerAcceptance) async {
        guard let client = settings.makeClient() else {
            confirmationError = "Connect to the server before confirming."
            return
        }
        confirming = true
        confirmationError = nil
        defer { confirming = false }
        do {
            struct Response: Decodable { var eventId: String }
            let _: Response = try await client.post(
                "missions/\(trace.missionId)/accept-result",
                body: ["result_digest": acceptance.resultDigest])
            await onConfirmed?()
        } catch let error as APIError {
            confirmationError = error.message
        } catch {
            confirmationError = productErrorMessage(error)
        }
    }

    private func createVerificationFollowup(_ followup: ProductVerificationFollowup) async {
        guard let client = settings.makeClient() else {
            followupError = "Connect to the server before creating Work."
            return
        }
        creatingFollowup = true
        followupError = nil
        defer { creatingFollowup = false }
        do {
            let work = try await client.createProductWork(text: followup.text,
                repoRoot: followup.repoRoot, idempotencyKey: followupRequestID)
            followupWorkID = work.workId
        } catch let error as APIError {
            followupError = error.message
        } catch {
            followupError = productErrorMessage(error)
        }
    }

    @ViewBuilder
    private func tracePaths(_ title: String, values: [String]) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(title)
                .font(.caption.weight(.semibold))
                .foregroundStyle(DS.inkDim)
            if values.isEmpty {
                Text("Not recorded").foregroundStyle(DS.inkDim)
            } else {
                ForEach(values, id: \.self) { value in
                    Text(value)
                        .font(.system(.caption, design: .monospaced))
                        .foregroundStyle(DS.ink)
                        .fixedSize(horizontal: false, vertical: true)
                        .textSelection(.enabled)
                }
            }
        }
        .padding(.vertical, 4)
    }

    private var deltaLabel: String {
        switch trace.interpretationDelta.status {
        case "unchanged": "Recorded wording is unchanged"
        case "changed": "Build wording differs from the approved source"
        default: "Interpretation delta is not recorded"
        }
    }

    private var deltaSymbol: String {
        trace.interpretationDelta.status == "unchanged"
            ? "equal.circle.fill" : "arrow.triangle.branch"
    }

    private var deltaColor: Color {
        trace.interpretationDelta.status == "unchanged" ? DS.green : DS.amber
    }

    private func criterionStatus(_ status: String) -> String {
        switch status {
        case "supported": "Criterion evidence recorded"
        case "mission_evidence_recorded": "Mission-level evidence only"
        case "failed": "Recorded evidence failed"
        default: "Evidence missing"
        }
    }

    private func criterionSymbol(_ status: String) -> String {
        switch status {
        case "supported": "checkmark.circle.fill"
        case "failed": "xmark.circle.fill"
        default: "questionmark.circle"
        }
    }

    private func criterionColor(_ status: String) -> Color {
        switch status {
        case "supported": DS.green
        case "failed": DS.red
        default: DS.amber
        }
    }

    private func claimLabel(_ status: String?) -> String {
        switch status {
        case "confirmed": "Confirmed"
        case "failed": "Failed"
        case "not_applicable": "Not applicable"
        default: "Not recorded"
        }
    }
}

private struct ProductDecisionTarget: Identifiable {
    let id: String
}

private struct ProductDecisionReviewView: View {
    @Environment(AppStore.self) private var store
    @Environment(\.dismiss) private var dismiss
    let decisionID: String

    private var decision: Decision? {
        store.decisions.first { $0.id == decisionID }
    }

    var body: some View {
        NavigationStack {
            Group {
                if let decision {
                    ScrollView {
                        DecisionCardView(
                            decision: decision,
                            highlighted: true,
                            actionFirst: true,
                            onAnswered: { dismiss() })
                            .padding()
                    }
                } else {
                    ContentUnavailableView(
                        "Decision no longer available",
                        systemImage: "checkmark.circle",
                        description: Text("It may already have been answered."))
                }
            }
            .background(DS.bg)
            .navigationTitle("Review decision")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Done") { dismiss() }
                }
            }
            .task { await store.refreshDecisions() }
        }
        .presentationBackground(DS.bg)
    }
}

private struct ProductLongTextView: View {
    let title: String
    let text: String

    var body: some View {
        ScrollView {
            Text(text)
                .font(.body)
                .foregroundStyle(DS.ink)
                .textSelection(.enabled)
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding()
        }
        .background(DS.bg)
        .navigationTitle(title)
        .navigationBarTitleDisplayMode(.inline)
    }
}

private struct ProductProofRow: View {
    let step: ProductProofStep

    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack(spacing: 8) {
                Image(systemName: symbol)
                    .foregroundStyle(color)
                    .accessibilityHidden(true)
                Text(step.title).font(.headline)
                Spacer(minLength: 0)
                Text(statusLabel)
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(color)
            }
            if let summary = step.summary, !summary.isEmpty {
                Text(summary)
                    .font(.callout)
                    .foregroundStyle(DS.inkDim)
            }
        }
        .accessibilityElement(children: .combine)
    }

    private var statusLabel: String {
        step.status.replacingOccurrences(of: "_", with: " ").capitalized
    }

    private var symbol: String {
        switch step.status {
        case "confirmed": "checkmark.circle.fill"
        case "failed": "xmark.circle.fill"
        default: "circle.dashed"
        }
    }

    private var color: Color {
        switch step.status {
        case "confirmed": DS.green
        case "failed": DS.red
        default: DS.inkDim
        }
    }
}

private struct ProductBuildRow: View {
    @Environment(\.dynamicTypeSize) private var typeSize
    let build: ProductBuild
    var isSidebar = false

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(build.title)
                .font(.title3)
                .foregroundStyle(DS.ink)
                .lineLimit(typeSize.isAccessibilitySize ? nil : 3)
            if !(isSidebar && typeSize.isAccessibilitySize) {
                Text(build.stateDetail)
                    .font(.body)
                    .foregroundStyle(DS.inkDim)
                    .lineLimit(typeSize.isAccessibilitySize ? nil : 2)
            }
            if typeSize.isAccessibilitySize {
                VStack(alignment: .leading, spacing: 5) {
                    ProductStateLabel(label: build.state)
                    if let slug = build.repository.slug, !slug.isEmpty {
                        Text(slug).font(.caption).foregroundStyle(DS.inkDim)
                    }
                    if let stamp = build.updatedAt,
                       let relative = Format.relative(stamp) {
                        Text(relative).font(.caption).foregroundStyle(DS.inkDim)
                    }
                }
            } else {
                HStack(spacing: 8) {
                    ProductStateLabel(label: build.state)
                    if let slug = build.repository.slug, !slug.isEmpty {
                        Text(slug).font(DSType.caption.font).foregroundStyle(DS.inkDim)
                    }
                    Spacer(minLength: 0)
                    if let stamp = build.updatedAt,
                       let relative = Format.relative(stamp) {
                        Text(relative).font(DSType.caption.font).foregroundStyle(DS.inkDim)
                    }
                }
            }
        }
        .padding(.vertical, 8)
        .accessibilityElement(children: .combine)
    }
}

struct LibraryView: View {
    @Environment(SettingsStore.self) private var settings
    @Environment(\.horizontalSizeClass) private var horizontalSizeClass
    @State private var content: ProductLoad<ProductLibraryPage> = .loading
    @State private var showOperator = false
    @State private var proofSelection: LibrarySelection?
    @State private var selectedSelection: LibrarySelection?
    @State private var query = ""
    @State private var isLoadingMore = false
    @State private var loadMoreError: String?

    var body: some View {
        Group {
            if horizontalSizeClass == .regular {
                regularWorkspace
            } else {
                compactWorkspace
            }
        }
        .sheet(isPresented: $showOperator) { OperatorHubView() }
        .task {
            await load()
            #if DEBUG
            if let itemID = UserDefaults.standard.string(
                forKey: "agentos-library"), itemID != "list" {
                open(itemID)
            }
            #endif
        }
        .onChange(of: horizontalSizeClass) { _, sizeClass in
            guard let current = selectedSelection ?? proofSelection else { return }
            if sizeClass == .regular {
                selectedSelection = current
                proofSelection = nil
            } else {
                proofSelection = current
                selectedSelection = nil
            }
        }
    }

    private var compactWorkspace: some View {
        NavigationStack {
            VStack(spacing: 0) {
                compactCollection
            }
                .background(DS.bg)
                .navigationTitle("Library")
                .toolbar { operatorToolbar }
                .searchable(text: $query, prompt: "Search Library")
                .refreshable { await load() }
                .navigationDestination(for: LibrarySelection.self) { selection in
                    libraryDetail(selection)
                }
                .navigationDestination(item: $proofSelection) { selection in
                    libraryDetail(selection)
                }
        }
    }

    private var regularWorkspace: some View {
        NavigationSplitView {
            NavigationStack {
                VStack(spacing: 0) {
                    regularCollection
                }
                    .background(DS.bg)
                    .navigationTitle("Library")
                    .navigationBarTitleDisplayMode(.inline)
                    .toolbarVisibility(.visible, for: .navigationBar)
                    .toolbar { operatorToolbar }
                    .searchable(text: $query, prompt: "Search Library")
                    .refreshable { await load() }
                    .navigationSplitViewColumnWidth(min: 320, ideal: 400, max: 480)
            }
        } detail: {
            NavigationStack {
                Group {
                    if let selectedSelection {
                        libraryDetail(selectedSelection)
                    } else {
                        ContentUnavailableView(
                            "Select a Library item",
                            systemImage: "books.vertical",
                            description: Text(
                                "Choose a Visual or Knowledge entry to review its sources and provenance."))
                    }
                }
                .background(DS.bg)
            }
        }
        .navigationSplitViewStyle(.balanced)
    }

    @ToolbarContentBuilder
    private var operatorToolbar: some ToolbarContent {
        ToolbarItem(placement: .topBarTrailing) {
            Button { showOperator = true } label: {
                Image(systemName: "ellipsis.circle")
            }
            .accessibilityLabel("Open Operator tools")
        }
    }

    @ViewBuilder
    private var compactCollection: some View {
        switch content {
        case .loading:
            ProgressView("Loading Library…")
        case .failed(let message):
            ProductFailureView(title: "Library unavailable", message: message) {
                content = .loading
                await load()
            }
        case .loaded(let page):
            let visuals = filteredVisuals(page.visuals)
            let knowledge = filteredKnowledge(page.knowledge)
            if visuals.isEmpty && knowledge.isEmpty {
                if query.isEmpty {
                    ContentUnavailableView(
                        "Library is empty",
                        systemImage: "books.vertical",
                        description: Text(
                            "Accepted Visuals and durable Knowledge will appear here."))
                } else {
                    ContentUnavailableView.search(text: query)
                }
            } else {
                List {
                    librarySections(visuals: visuals, knowledge: knowledge,
                                    usesSelection: false)
                    paginationSection(page.pagination)
                }
                .listStyle(.insetGrouped)
            }
        }
    }

    @ViewBuilder
    private var regularCollection: some View {
        switch content {
        case .loading:
            ProgressView("Loading Library…")
        case .failed(let message):
            ProductFailureView(title: "Library unavailable", message: message) {
                content = .loading
                await load()
            }
        case .loaded(let page):
            let visuals = filteredVisuals(page.visuals)
            let knowledge = filteredKnowledge(page.knowledge)
            if visuals.isEmpty && knowledge.isEmpty {
                if query.isEmpty {
                    ContentUnavailableView(
                        "Library is empty",
                        systemImage: "books.vertical",
                        description: Text(
                            "Accepted Visuals and durable Knowledge will appear here."))
                } else {
                    ContentUnavailableView.search(text: query)
                }
            } else {
                List(selection: $selectedSelection) {
                    librarySections(visuals: visuals, knowledge: knowledge,
                                    usesSelection: true)
                    paginationSection(page.pagination)
                }
                .listStyle(.sidebar)
            }
        }
    }

    @ViewBuilder
    private func librarySections(
        visuals: [ProductVisual], knowledge: [ProductKnowledge],
        usesSelection: Bool
    ) -> some View {
        if !visuals.isEmpty {
            Section("Visuals") {
                ForEach(visuals) { visual in
                    if usesSelection {
                        ProductVisualRow(item: visual, isSidebar: true)
                            .tag(LibrarySelection.visual(visual.id))
                    } else {
                        NavigationLink(value: LibrarySelection.visual(visual.id)) {
                            ProductVisualRow(item: visual)
                        }
                    }
                }
            }
        }
        if !knowledge.isEmpty {
            Section("Knowledge") {
                ForEach(knowledge) { item in
                    if usesSelection {
                        ProductKnowledgeRow(item: item)
                            .tag(LibrarySelection.knowledge(item.id))
                    } else {
                        NavigationLink(value: LibrarySelection.knowledge(item.id)) {
                            ProductKnowledgeRow(item: item)
                        }
                    }
                }
            }
        }
    }

    @ViewBuilder
    private func paginationSection(_ pagination: ProductLibraryPagination) -> some View {
        if pagination.truncated || loadMoreError != nil {
            Section {
                if pagination.truncated && pagination.limit < 100 {
                    Button {
                        Task { await loadMore() }
                    } label: {
                        if isLoadingMore {
                            Label("Loading older Knowledge…", systemImage: "hourglass")
                        } else {
                            Label("Load older Knowledge", systemImage: "arrow.down")
                        }
                    }
                    .disabled(isLoadingMore)
                } else if pagination.truncated {
                    Text("Showing the 100 most recent Knowledge records.")
                        .foregroundStyle(DS.inkDim)
                }
                if let loadMoreError {
                    Text(loadMoreError)
                        .font(.callout)
                        .foregroundStyle(DS.red)
                }
            } footer: {
                if pagination.truncated && pagination.limit < 100 {
                    Text(pagination.returned == 1
                         ? "Showing the 1 most recent Knowledge record."
                         : "Showing the \(pagination.returned) most recent Knowledge records.")
                }
            }
        }
    }

    @ViewBuilder
    private func libraryDetail(_ selection: LibrarySelection) -> some View {
        if case .loaded(let page) = content {
            switch selection {
            case .visual(let itemID):
                if let item = page.visuals.first(where: { $0.id == itemID }) {
                    ProductVisualDetailView(item: item)
                } else {
                    unavailableDetail
                }
            case .knowledge(let itemID):
                if let item = page.knowledge.first(where: { $0.id == itemID }) {
                    ProductKnowledgeDetailView(item: item)
                } else {
                    unavailableDetail
                }
            }
        } else {
            unavailableDetail
        }
    }

    private var unavailableDetail: some View {
        ContentUnavailableView(
            "Library item unavailable", systemImage: "books.vertical",
            description: Text("This Library item could not be loaded."))
    }

    private func load() async {
        guard let client = settings.makeClient() else {
            content = .failed("Add a server and token in Operator settings.")
            return
        }
        do {
            let page: ProductLibraryPage = try await client.get(
                "library/knowledge", namespace: .product)
            content = .loaded(page)
            loadMoreError = nil
            if horizontalSizeClass == .regular, selectedSelection == nil {
                if let visual = filteredVisuals(page.visuals).first {
                    selectedSelection = .visual(visual.id)
                } else if let knowledge = filteredKnowledge(page.knowledge).first {
                    selectedSelection = .knowledge(knowledge.id)
                }
            }
        } catch {
            content = .failed(productErrorMessage(error))
        }
    }

    private func loadMore() async {
        guard !isLoadingMore, case .loaded = content,
              let client = settings.makeClient() else { return }
        isLoadingMore = true
        loadMoreError = nil
        defer { isLoadingMore = false }
        do {
            let page: ProductLibraryPage = try await client.get(
                "library/knowledge", namespace: .product,
                query: ["limit": "100"])
            content = .loaded(page)
        } catch {
            loadMoreError = productErrorMessage(error)
        }
    }

    private func filteredKnowledge(_ items: [ProductKnowledge]) -> [ProductKnowledge] {
        let needle = normalizedQuery
        guard !needle.isEmpty else { return items }
        return items.filter { item in
            [item.statement, item.sourceStatement, item.detail, item.category,
             item.repository.slug, item.tags.joined(separator: " ")]
                .compactMap { $0 }
                .joined(separator: " ")
                .lowercased()
                .contains(needle)
        }
    }

    private func filteredVisuals(_ items: [ProductVisual]) -> [ProductVisual] {
        let needle = normalizedQuery
        guard !needle.isEmpty else { return items }
        return items.filter { visual in
            [visual.title, visual.description]
                .compactMap { $0 }
                .joined(separator: " ")
                .lowercased()
                .contains(needle)
        }
    }

    private var normalizedQuery: String {
        query.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    }

    private func open(_ itemID: String) {
        guard case .loaded(let page) = content else { return }
        let selection: LibrarySelection = page.visuals.contains(where: { $0.id == itemID })
            ? .visual(itemID) : .knowledge(itemID)
        if horizontalSizeClass == .regular {
            selectedSelection = selection
        } else {
            proofSelection = selection
        }
    }
}

private enum LibrarySelection: Hashable {
    case visual(String)
    case knowledge(String)
}

private struct ProductVisualRow: View {
    @Environment(\.dynamicTypeSize) private var typeSize
    let item: ProductVisual
    var isSidebar = false

    var body: some View {
        HStack(alignment: .top, spacing: 12) {
            if !typeSize.isAccessibilitySize {
                Image(systemName: "photo.on.rectangle.angled")
                    .font(.title3)
                    .foregroundStyle(DS.inkDim)
                    .frame(width: 28, height: 28)
                    .accessibilityHidden(true)
            }
            VStack(alignment: .leading, spacing: 5) {
                Text("Accepted Visual")
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(DS.green)
                Text(item.title)
                    .font(.body.weight(.semibold))
                    .foregroundStyle(DS.ink)
                    .lineLimit(typeSize.isAccessibilitySize ? nil : 3)
                if let detail = item.description, !detail.isEmpty,
                   !(isSidebar && typeSize.isAccessibilitySize) {
                    Text(detail)
                        .font(.callout)
                        .foregroundStyle(DS.inkDim)
                        .lineLimit(typeSize.isAccessibilitySize ? nil : 3)
                }
            }
        }
        .padding(.vertical, 4)
        .accessibilityElement(children: .combine)
    }
}

private struct ProductKnowledgeRow: View {
    @Environment(\.dynamicTypeSize) private var typeSize
    let item: ProductKnowledge

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(item.category)
                .font(.caption.weight(.semibold))
                .foregroundStyle(DS.inkDim)
            Text(item.statement)
                .font(.body)
                .foregroundStyle(DS.ink)
                .lineLimit(typeSize.isAccessibilitySize ? nil : 3)
            if typeSize.isAccessibilitySize {
                VStack(alignment: .leading, spacing: 3) {
                    if let slug = item.repository.slug, !slug.isEmpty {
                        Text(slug)
                    }
                    if let stamp = item.recordedAt,
                       let relative = Format.relative(stamp) {
                        Text(relative)
                    }
                }
                .font(.caption)
                .foregroundStyle(DS.inkDim)
            } else {
                HStack(spacing: 6) {
                    if let slug = item.repository.slug, !slug.isEmpty {
                        Text(slug)
                    }
                    if let stamp = item.recordedAt,
                       let relative = Format.relative(stamp) {
                        Text(relative)
                    }
                }
                .font(.caption)
                .foregroundStyle(DS.inkDim)
            }
        }
        .padding(.vertical, 4)
        .accessibilityElement(children: .combine)
    }
}

private struct ProductVisualDetailView: View {
    @Environment(\.dynamicTypeSize) private var typeSize
    let item: ProductVisual

    var body: some View {
        List {
            Section {
                Label("Accepted Visual", systemImage: "checkmark.circle.fill")
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(DS.green)
                Text(item.title)
                    .font(.title3.weight(.semibold))
                    .foregroundStyle(DS.ink)
                    .textSelection(.enabled)
                if let description = item.description, !description.isEmpty {
                    Text(description)
                        .font(.body)
                        .foregroundStyle(DS.inkDim)
                        .textSelection(.enabled)
                }
            }

            Section("Sources") {
                sourceWorkRow(item.sourceWork)
                sourceBuildRow(item.sourceBuild)
            }

            if let proof = item.proof, !proof.levels.isEmpty {
                Section("Proof") {
                    ForEach(proof.levels) { level in
                        proofRow(level)
                    }
                }
            }

            Section("Acceptance") {
                if let accepted = item.acceptedAt, !accepted.isEmpty {
                    LabeledContent(
                        "Accepted",
                        value: Format.dateTime(accepted) ?? accepted)
                } else {
                    Text("Acceptance time was not recorded.")
                        .foregroundStyle(DS.inkDim)
                }
                DisclosureGroup("Technical provenance") {
                    LabeledContent("Visual", value: item.id)
                    if let digest = item.digest, !digest.isEmpty {
                        LabeledContent("Digest", value: digest)
                    }
                    if let workID = item.sourceWork?.id, !workID.isEmpty {
                        LabeledContent("Work ID", value: workID)
                    }
                    if let buildID = item.sourceBuild?.id, !buildID.isEmpty {
                        LabeledContent("Build ID", value: buildID)
                    }
                }
            }
        }
        .listStyle(.insetGrouped)
        .navigationTitle("Visual")
        .navigationBarTitleDisplayMode(.inline)
    }

    @ViewBuilder
    private func sourceWorkRow(_ source: ProductVisualSource?) -> some View {
        if let id = source?.id, !id.isEmpty {
            NavigationLink {
                ProductWorkDetailView(workID: id)
            } label: {
                sourceLabel("Work", value: sourceValue(source) ?? id)
            }
            .accessibilityHint("Opens the source Work")
        } else if let value = sourceValue(source) {
            sourceLabel("Work", value: value)
        } else {
            sourceLabel("Work", value: "Not recorded")
                .foregroundStyle(DS.inkDim)
        }
    }

    @ViewBuilder
    private func sourceBuildRow(_ source: ProductVisualSource?) -> some View {
        if let id = source?.id, !id.isEmpty {
            NavigationLink {
                ProductBuildDetailView(buildID: id)
            } label: {
                sourceLabel("Build", value: sourceValue(source) ?? id)
            }
            .accessibilityHint("Opens the source Build")
        } else if let value = sourceValue(source) {
            sourceLabel("Build", value: value)
        } else {
            sourceLabel("Build", value: "Not recorded")
                .foregroundStyle(DS.inkDim)
        }
    }

    @ViewBuilder
    private func sourceLabel(_ label: String, value: String) -> some View {
        if typeSize.isAccessibilitySize {
            VStack(alignment: .leading, spacing: 4) {
                Text(label)
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(DS.inkDim)
                Text(value)
                    .foregroundStyle(DS.ink)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        } else {
            LabeledContent(label, value: value)
        }
    }

    @ViewBuilder
    private func proofRow(_ level: ProductVisualProofLevel) -> some View {
        let reached = level.status == "confirmed"
        let status = reached ? "Reached" : "Not reached"

        if typeSize.isAccessibilitySize {
            VStack(alignment: .leading, spacing: 8) {
                HStack(alignment: .firstTextBaseline, spacing: 10) {
                    Image(systemName: reached ? "checkmark.circle.fill" : "circle")
                        .foregroundStyle(reached ? DS.green : DS.inkDim)
                        .accessibilityHidden(true)
                    Text(level.label)
                        .font(.body.weight(.semibold))
                        .fixedSize(horizontal: false, vertical: true)
                }
                Text(status)
                    .font(.callout)
                    .foregroundStyle(DS.inkDim)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel("\(level.label), \(status)")
        } else {
            HStack(spacing: 10) {
                Image(systemName: reached ? "checkmark.circle.fill" : "circle")
                    .foregroundStyle(reached ? DS.green : DS.inkDim)
                    .accessibilityHidden(true)
                Text(level.label)
                Spacer()
                Text(status)
                    .font(.callout)
                    .foregroundStyle(DS.inkDim)
            }
            .accessibilityElement(children: .ignore)
            .accessibilityLabel("\(level.label), \(status)")
        }
    }

    private func sourceValue(_ source: ProductVisualSource?) -> String? {
        for value in [source?.title, source?.id].compactMap({ $0 })
            where !value.isEmpty {
            return value
        }
        return nil
    }
}

private struct ProductKnowledgeDetailView: View {
    @Environment(\.dynamicTypeSize) private var typeSize
    let item: ProductKnowledge

    var body: some View {
        List {
            Section(item.category) {
                Text(item.statement)
                    .font(.title3.weight(.semibold))
                    .foregroundStyle(DS.ink)
                    .textSelection(.enabled)
            }

            if !item.detail.isEmpty {
                Section("Details") {
                    Text(item.detail)
                        .font(.body)
                        .foregroundStyle(DS.ink)
                        .textSelection(.enabled)
                }
            }

            Section("Source") {
                if let provenance = item.provenance {
                    if let creator = provenance.creator, !creator.isEmpty {
                        provenanceLabel("Recorded by", value: Format.creator(creator))
                    }
                    if let build = provenance.sourceBuildId, !build.isEmpty {
                        NavigationLink {
                            ProductBuildDetailView(buildID: build)
                        } label: {
                            provenanceLabel("Build", value: "View source Build")
                        }
                        .accessibilityHint("Opens the source Build")
                    }
                    if hasTechnicalProvenance(provenance) {
                        DisclosureGroup("Technical provenance") {
                            if let type = provenance.sourceType, !type.isEmpty {
                                provenanceLabel(
                                    "Source type",
                                    value: Format.knowledgeSourceType(type))
                            }
                            if let source = provenance.sourceId, !source.isEmpty {
                                provenanceLabel(
                                    "Source record", value: source, exact: true)
                            }
                        }
                    }
                } else {
                    Text("No source provenance was recorded.")
                        .foregroundStyle(DS.inkDim)
                }
                if let slug = item.repository.slug, !slug.isEmpty {
                    provenanceLabel("Project", value: slug)
                }
                if let recorded = item.recordedAt, !recorded.isEmpty {
                    provenanceLabel(
                        "Recorded",
                        value: Format.dateTime(recorded) ?? recorded)
                }
                if let source = item.sourceStatement,
                   !source.isEmpty, source != item.statement {
                    DisclosureGroup("Original record") {
                        Text(source)
                            .font(.callout)
                            .foregroundStyle(DS.inkDim)
                            .textSelection(.enabled)
                    }
                }
            }

            if !item.tags.isEmpty {
                Section("Tags") {
                    Text(item.tags.joined(separator: " · "))
                        .font(.callout)
                        .foregroundStyle(DS.inkDim)
                }
            }
        }
        .listStyle(.insetGrouped)
        .navigationTitle("Knowledge")
        .navigationBarTitleDisplayMode(.inline)
    }

    @ViewBuilder
    private func provenanceLabel(
        _ label: String, value: String, exact: Bool = false
    ) -> some View {
        if typeSize.isAccessibilitySize {
            VStack(alignment: .leading, spacing: 4) {
                Text(label)
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(DS.inkDim)
                Text(value)
                    .font(exact ? .caption.monospaced() : .body)
                    .foregroundStyle(DS.ink)
                    .fixedSize(horizontal: false, vertical: true)
                    .textSelection(.enabled)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .accessibilityElement(children: .combine)
        } else if exact {
            LabeledContent {
                Text(value)
                    .font(.caption.monospaced())
                    .textSelection(.enabled)
            } label: {
                Text(label)
            }
        } else {
            LabeledContent(label, value: value)
        }
    }

    private func hasTechnicalProvenance(
        _ provenance: ProductKnowledgeProvenance
    ) -> Bool {
        [provenance.sourceType, provenance.sourceId]
            .compactMap { $0 }
            .contains { !$0.isEmpty }
    }
}

private struct ProductStateLabel: View {
    let label: String

    var body: some View {
        HStack(spacing: 6) {
            Image(systemName: symbol)
                .accessibilityHidden(true)
            Text(label)
                .lineLimit(1)
                .fixedSize(horizontal: true, vertical: false)
        }
        .font(.caption.weight(.semibold))
        .foregroundStyle(color)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(label)
    }

    private var symbol: String {
        switch label.lowercased() {
        case "needs you": "exclamationmark.circle.fill"
        case "note": "doc.text"
        case "planning": "ellipsis.circle.fill"
        case "building": "play.circle.fill"
        case "ready to review": "checkmark.circle"
        case "finished": "checkmark.circle.fill"
        case "couldn’t finish": "xmark.circle.fill"
        case "stopped": "stop.circle.fill"
        default: "questionmark.circle"
        }
    }

    private var color: Color {
        switch label.lowercased() {
        case "needs you": DS.amber
        case "note", "stopped": DS.inkDim
        case "finished": DS.green
        case "couldn’t finish": DS.red
        case "planning", "building", "ready to review": DS.green
        default: DS.inkDim
        }
    }
}

private struct OperatorHubView: View {
    @Environment(\.dismiss) private var dismiss
    @Environment(\.dynamicTypeSize) private var typeSize
    @State private var path: [OperatorDestination] = {
        #if DEBUG
        if let raw = UserDefaults.standard.string(forKey: "agentos-operator") {
            return OperatorDestination(rawValue: raw).map { [$0] } ?? []
        }
        #endif
        return []
    }()
    @State private var routedDecisionID: String?

    var body: some View {
        NavigationStack(path: $path) {
            List {
                Section("Monitor and guide") {
                    row("Operations", symbol: "waveform.path.ecg", destination: .operations)
                    row("Brain", symbol: "bubble.left.and.bubble.right", destination: .brain)
                }
                Section("Plan and review") {
                    row("Backlog", symbol: "text.badge.plus", destination: .backlog)
                    row("History", symbol: "clock.arrow.circlepath", destination: .history)
                }
                Section("App") {
                    row("Settings", symbol: "gearshape", destination: .settings)
                }
            }
            .navigationTitle("Operator")
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Done") { dismiss() }
                }
            }
            .navigationDestination(for: OperatorDestination.self) { item in
                switch item {
                case .operations:
                    WorkView(
                        ownsNavigation: false,
                        showsDismissButton: false,
                        initialDecisionID: routedDecisionID)
                case .brain:
                    BrainView(showsDismissButton: false) { decisionID in
                        routedDecisionID = decisionID
                        path = [.operations]
                    }
                case .backlog:
                    BacklogView(ownsNavigation: false, showsDismissButton: false)
                case .history:
                    HistoryView(ownsNavigation: false, showsDismissButton: false)
                case .settings:
                    SettingsView(showsDismissButton: false)
                }
            }
        }
    }

    private func row(
        _ title: String, symbol: String, destination value: OperatorDestination
    ) -> some View {
        NavigationLink(value: value) {
            if typeSize.isAccessibilitySize {
                Text(title)
                    .fixedSize(horizontal: false, vertical: true)
            } else {
                Label(title, systemImage: symbol)
            }
        }
    }
}

private enum OperatorDestination: String, Hashable {
    case operations, brain, backlog, history, settings
}
