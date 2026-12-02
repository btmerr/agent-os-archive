import SwiftUI

/// Direction-C field voice: LABEL over field. The token is the shared
/// bearer from the Mac; Universal Clipboard is the transport.
struct SettingsView: View {
    private enum ConnectionField: Hashable {
        case serverURL, agentToken
    }

    private enum Section: String, CaseIterable {
        case connection, automation, brain, notifications

        var title: String {
            switch self {
            case .connection: "Connection"
            case .automation: "Automation"
            case .brain: "Brain"
            case .notifications: "Notifications"
            }
        }
    }

    private static let automationKeys = [
        "workflow.mode",
        "verify.scope",
        "admission.max_concurrent_per_repo",
        "review.shadow_enabled",
        "github.automerge",
    ]
    private static let brainKeys = [
        "brain.enabled",
        "brain.mode",
        "brain.transport",
        "brain.model",
        "brain.conversation_model",
        "brain.monitor_model",
        "brain.effort",
        "brain.autonomy",
    ]

    @Environment(SettingsStore.self) private var settings
    @Environment(AppStore.self) private var store
    @Environment(\.grid) private var grid
    @Environment(\.dismiss) private var dismiss
    @Environment(\.dynamicTypeSize) private var typeSize

    @State private var urlDraft = ""
    @State private var tokenDraft = ""
    @State private var section: Section = .connection
    @State private var stringDrafts: [String: String] = [:]
    @State private var policyNote: String?
    @State private var policyFailure: String?
    @State private var githubRows: [JSONValue] = []
    @State private var selectedGitHubRepo = ""
    @State private var showRepositoryLinker = false
    @State private var isLoadingGitHubRepos = false
    @State private var repositoryNote: String?
    @State private var repositoryFailure: String?
    @FocusState private var focusedConnectionField: ConnectionField?

    private let showsDismissButton: Bool
    private let isFirstRun: Bool
    private let startOnRepositories: Bool

    init(
        startOnBrain: Bool = false,
        showsDismissButton: Bool = true,
        isFirstRun: Bool = false,
        startOnRepositories: Bool = false
    ) {
        self.showsDismissButton = showsDismissButton
        self.isFirstRun = isFirstRun
        self.startOnRepositories = startOnRepositories
        var initial: Section = startOnBrain ? .brain : .connection
        #if DEBUG
        if !startOnBrain,
           let raw = UserDefaults.standard.string(forKey: "agentos-settings"),
           let requested = Section(rawValue: raw) {
            initial = requested
        }
        #endif
        _section = State(initialValue: initial)
        _showRepositoryLinker = State(initialValue: startOnRepositories)
    }

    var body: some View {
        VStack(spacing: 0) {
            if !isFirstRun { sectionTabs }
            settingsScroll
        }
        .background(DS.bg)
        .navigationTitle(isFirstRun ? "Connect to Agent OS" : "Settings")
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            if showsDismissButton && settings.isConfigured && !isFirstRun {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { dismiss() }
                }
            }
        }
        .interactiveDismissDisabled(isFirstRun && !settings.isConfigured)
        .onAppear {
            urlDraft = settings.baseURLString
            tokenDraft = settings.token
        }
        .task(id: section) {
            guard section == .automation || section == .brain,
                  settings.isConfigured else { return }
            await loadPolicyIfNeeded()
        }
        .task {
            if startOnRepositories && settings.isConfigured {
                await loadGitHubRepositories()
                #if DEBUG
                if UserDefaults.standard.string(
                        forKey: "agentos-prove-repository-link") != nil {
                    await linkSelectedRepository()
                }
                #endif
            }
            #if DEBUG
            if UserDefaults.standard.string(
                forKey: "agentos-test-connection") != nil {
                await settings.testConnection()
            }
            #endif
        }
    }

    @ViewBuilder private var sectionTabs: some View {
        if typeSize.isAccessibilitySize {
            VStack(alignment: .leading, spacing: 0) {
                Picker("Settings section", selection: $section) {
                    ForEach(Section.allCases, id: \.self) { candidate in
                        Text(candidate.title).tag(candidate)
                    }
                }
                .pickerStyle(.menu)
                .labelsHidden()
                .frame(minHeight: 44)
                .accessibilityLabel("Settings section")
                .accessibilityValue(section.title)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, 16)
            .padding(.vertical, 8)
            .disabled(!settings.isConfigured)
            .onChange(of: section) { _, _ in resetPolicyFeedback() }
            .overlay(alignment: .bottom) { HairlineDivider() }
        } else {
            Picker("Settings section", selection: $section) {
                ForEach(Section.allCases, id: \.self) { candidate in
                    Text(candidate.title).tag(candidate)
                }
            }
            .pickerStyle(.segmented)
            .disabled(!settings.isConfigured)
            .frame(minHeight: 44)
            .padding(.horizontal, 16)
            .padding(.vertical, 8)
            .onChange(of: section) { _, _ in resetPolicyFeedback() }
            .overlay(alignment: .bottom) { HairlineDivider() }
        }
    }

    private var settingsScroll: some View {
        ScrollViewReader { proxy in
            ScrollView {
                VStack(alignment: .leading, spacing: 0) {
                if AppFont.isFallback {
                    Text("font fallback: SF Mono")
                        .font(DSType.caption.font)
                        .foregroundStyle(DS.inkDim)
                        .gridPad(cols: 2, rows: 0.5)
                }

                switch section {
                case .connection:
                    connectionSettings
                case .automation:
                    policySettings(
                        title: "automation",
                        intro: "Choose how Agent OS verifies, reviews, and delivers work.",
                        keys: Self.automationKeys)
                case .brain:
                    policySettings(
                        title: "brain",
                        intro: "Choose how the Brain guides work and watches runs.",
                        keys: Self.brainKeys)
                case .notifications:
                    NotificationSettingsSection()
                }

                    Spacer(minLength: grid.row)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            .scrollDismissesKeyboard(.interactively)
            .task(id: startOnRepositories) {
                guard startOnRepositories && settings.isConfigured else { return }
                await Task.yield()
                proxy.scrollTo("repository-settings", anchor: .top)
            }
        }
    }

    @ViewBuilder private var connectionSettings: some View {
        if isFirstRun && !typeSize.isAccessibilitySize {
            Text(
                "Enter the server address and agent token from your Mac. The token stays in Keychain.")
                .font(.callout)
                .foregroundStyle(DS.inkDim)
                .lineSpacing(grid.bodyLineSpacing)
            .gridPad(cols: 2, rows: 1)
        }

        fieldLabel("server url")
            .padding(
                .top,
                isFirstRun && !typeSize.isAccessibilitySize ? 0 : grid.row)
        field {
            TextField(SettingsStore.defaultBaseURL, text: $urlDraft)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
                .keyboardType(.URL)
                .textContentType(.URL)
                .focused($focusedConnectionField, equals: .serverURL)
                .submitLabel(.next)
                .onSubmit { focusedConnectionField = .agentToken }
        }

        fieldLabel("agent token")
        field {
            SecureField("paste from the Mac", text: $tokenDraft)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
                .textContentType(.password)
                .focused($focusedConnectionField, equals: .agentToken)
                .submitLabel(isFirstRun ? .go : .done)
                .onSubmit { submitConnectionDraft() }
        }

        if !isFirstRun {
            Text("On the Mac, copy the agent token, then paste it here.")
                .font(DSType.narrative.font)
                .foregroundStyle(DS.inkDim)
                .lineSpacing(grid.bodyLineSpacing)
                .gridPad(cols: 2, rows: 1)
        }

        if isFirstRun {
            saveConnectionButton
                .gridPad(cols: 2, rows: 0.5)
        } else {
            ViewThatFits(in: .horizontal) {
                HStack(spacing: 2 * grid.cell) {
                    saveConnectionButton
                    testConnectionButton
                }
                VStack(alignment: .leading, spacing: grid.row / 2) {
                    saveConnectionButton
                    testConnectionButton
                }
            }
            .gridPad(cols: 2, rows: 0.5)
        }

        connectionRow
            .gridPad(cols: 2, rows: 0.5)

        if settings.isConfigured && !isFirstRun {
            HairlineDivider().gridPad(cols: 2, rows: 0.5)
            repositorySettings
        }
    }

    @ViewBuilder private var repositorySettings: some View {
        SectionHeader(title: "repositories")
            .id("repository-settings")

        let linked = store.repositories.compactMap { row -> String? in
            guard let root = row["root"]?.string, !root.isEmpty else {
                return nil
            }
            return row["slug"]?.string ?? Format.repoName(root)
        }
        if linked.isEmpty {
            Text("No repositories linked yet.")
                .font(DSType.narrative.font)
                .foregroundStyle(DS.inkDim)
                .gridPad(cols: 2, rows: 0.5)
        } else {
            Text(linked.joined(separator: " · "))
                .font(DSType.command.font)
                .foregroundStyle(DS.inkDim)
                .lineLimit(typeSize.isAccessibilitySize ? nil : 3)
                .gridPad(cols: 2, rows: 0.5)
                .accessibilityLabel(
                    "Linked repositories: \(linked.joined(separator: ", "))")
        }

        Button {
            showRepositoryLinker.toggle()
            if showRepositoryLinker && githubRows.isEmpty {
                Task { await loadGitHubRepositories() }
            }
        } label: {
            HStack(alignment: .firstTextBaseline, spacing: grid.cell) {
                Text(showRepositoryLinker ? "Hide GitHub repositories"
                                          : "Link a GitHub repository")
                    .fixedSize(horizontal: false, vertical: true)
                Spacer(minLength: grid.cell)
                Image(systemName: showRepositoryLinker
                      ? "chevron.down" : "chevron.right")
                    .font(.footnote.weight(.semibold))
                    .dynamicTypeSize(...DynamicTypeSize.accessibility1)
                    .foregroundStyle(DS.inkDim)
                    .accessibilityHidden(true)
            }
            .contentShape(Rectangle())
        }
        .font(.body.weight(.semibold))
        .foregroundStyle(DS.ink)
        .accessibilityValue(showRepositoryLinker ? "Expanded" : "Collapsed")
        .accessibilityHint("Shows repositories available to link")
        .gridPad(cols: 2, rows: 0.5)

        if showRepositoryLinker {
            if isLoadingGitHubRepos {
                Text("Loading GitHub repositories…")
                    .font(DSType.narrative.font)
                    .foregroundStyle(DS.inkDim)
                    .gridPad(cols: 2, rows: 0.5)
            } else if githubRows.isEmpty, repositoryFailure == nil {
                EmptyStateRow(text: "No GitHub repositories available to link.")
            } else if !githubRows.isEmpty {
                fieldLabel("GitHub repository")
                field {
                    Picker("GitHub repository", selection: $selectedGitHubRepo) {
                        ForEach(
                            githubRows.compactMap { $0["slug"]?.string },
                            id: \.self
                        ) { slug in
                            Text(slug).tag(slug)
                        }
                    }
                    .pickerStyle(.menu)
                }
                ActionButton(
                    title: "Link Repository",
                    busy: store.pending.contains("repo-link")
                ) {
                    Task { await linkSelectedRepository() }
                }
                .disabled(selectedGitHubRepo.isEmpty)
                .opacity(selectedGitHubRepo.isEmpty ? 0.5 : 1)
                .gridPad(cols: 2, rows: 0.5)
            }
        }

        if let repositoryNote {
            Label(repositoryNote, systemImage: "checkmark.circle.fill")
                .font(DSType.caption.font)
                .foregroundStyle(DS.green)
                .gridPad(cols: 2, rows: 0.5)
        }
        if let repositoryFailure {
            ErrorBanner(message: repositoryFailure)
                .gridPad(cols: 2, rows: 0.25)
        }
    }

    @ViewBuilder private func policySettings(
        title: String, intro: String, keys: [String]
    ) -> some View {
        if !typeSize.isAccessibilitySize {
            Text(intro)
                .font(DSType.narrative.font)
                .foregroundStyle(DS.inkDim)
                .gridPad(cols: 2, rows: 1)
        }

        let failureMessage = policyFailure ?? store.policyError?.message
        if store.policy.isEmpty {
            if let failureMessage {
                ContentUnavailableView {
                    Label(
                        "\(title.capitalized) settings unavailable",
                        systemImage: "exclamationmark.triangle")
                } description: {
                    Text(failureMessage)
                } actions: {
                    Button("Try Again") {
                        Task { await reloadPolicy() }
                    }
                    .buttonStyle(.borderedProminent)
                }
                .frame(maxWidth: .infinity, minHeight: 14 * grid.row)
            } else {
                Text("Loading settings…")
                    .font(DSType.narrative.font)
                    .foregroundStyle(DS.inkDim)
                    .gridPad(cols: 2, rows: 1)
            }
        } else {
            ForEach(keys, id: \.self) { key in
                if let entry = store.policy[key] {
                    policyRow(key, entry: entry)
                    HairlineDivider().gridPad(cols: 2)
                }
            }
            if let message = policyNote {
                Label(message, systemImage: "checkmark.circle.fill")
                    .font(DSType.caption.font)
                    .foregroundStyle(DS.green)
                    .gridPad(cols: 2, rows: 0.5)
                    .accessibilityLabel(message)
            }
            if let failureMessage {
                ErrorBanner(message: failureMessage)
                    .gridPad(cols: 2, rows: 0.25)
                ActionButton(title: "Try Again") {
                    Task { await reloadPolicy() }
                }
                .gridPad(cols: 2, rows: 0.25)
            }
        }
    }

    private func policyRow(_ key: String, entry: PolicyEntry) -> some View {
        VStack(alignment: .leading, spacing: grid.row / 3) {
            if typeSize.isAccessibilitySize {
                Text(policyLabel(key))
                    .font(.headline)
                    .foregroundStyle(DS.ink)
                Text(policyHelp(key))
                    .font(.footnote)
                    .foregroundStyle(DS.inkDim)
                policyControl(key, entry: entry)
                    .frame(maxWidth: .infinity, alignment: .leading)
            } else {
                HStack(alignment: .center, spacing: grid.cell) {
                    Text(policyLabel(key))
                        .font(.body.weight(.semibold))
                        .foregroundStyle(DS.ink)
                    Spacer(minLength: grid.cell)
                    policyControl(key, entry: entry)
                }
                Text(policyHelp(key))
                    .font(.footnote)
                    .foregroundStyle(DS.inkDim)
                    .lineSpacing(grid.bodyLineSpacing)
            }
            if entry.modified == true,
               entry.safetyFloor != true,
               let defaultValue = entry.defaultValue {
                Button("Reset to Default") {
                    Task { await applyPolicy(key, value: defaultValue) }
                }
                .font(.footnote.weight(.semibold))
                .foregroundStyle(DS.ink)
                .frame(minHeight: 44)
                .disabled(store.policyPending.contains(key))
                .accessibilityHint(
                    "Restores \(policyLabel(key)) to \(defaultValue.display)")
            }
        }
        .gridPad(cols: 2, rows: 0.75)
        .opacity(store.policyPending.contains(key) ? 0.5 : 1)
    }

    @ViewBuilder private func policyControl(
        _ key: String, entry: PolicyEntry
    ) -> some View {
        switch entry.type {
        case "bool":
            Toggle(
                policyLabel(key),
                isOn: Binding(
                    get: { entry.value.boolValue ?? false },
                    set: { next in
                        Task { await applyPolicy(key, value: .bool(next)) }
                    }
                )
            )
            .labelsHidden()
            .tint(DS.green)
            .disabled(store.policyPending.contains(key))
            .accessibilityLabel(policyLabel(key))
            .accessibilityValue(entry.value.boolValue == true ? "On" : "Off")

        case "enum":
            Menu {
                ForEach(entry.bounds?.array?.compactMap(\.string) ?? [], id: \.self) {
                    option in
                    Button(policyOptionLabel(option)) {
                        Task { await applyPolicy(key, value: .string(option)) }
                    }
                }
            } label: {
                controlLabel(
                    policyOptionLabel(entry.value.display),
                    chevron: true)
            }
            .buttonStyle(.plain)
            .disabled(store.policyPending.contains(key))
            .accessibilityLabel(policyLabel(key))
            .accessibilityValue(policyOptionLabel(entry.value.display))

        case "int":
            HStack(spacing: grid.cell) {
                Button {
                    Task {
                        await applyPolicy(
                            key, value: .number(Double(
                                max(policyMinimum(entry), (entry.value.int ?? 1) - 1))))
                    }
                } label: {
                    Image(systemName: "minus")
                        .frame(width: 44, height: 44)
                        .contentShape(Rectangle())
                }
                .accessibilityLabel("Decrease \(policyLabel(key))")
                Text(entry.value.display)
                    .font(.body.weight(.semibold))
                    .frame(minWidth: 2 * grid.cell)
                Button {
                    Task {
                        await applyPolicy(
                            key, value: .number(Double(
                                min(policyMaximum(entry), (entry.value.int ?? 1) + 1))))
                    }
                } label: {
                    Image(systemName: "plus")
                        .frame(width: 44, height: 44)
                        .contentShape(Rectangle())
                }
                .accessibilityLabel("Increase \(policyLabel(key))")
            }
            .font(.body)
            .foregroundStyle(DS.ink)
            .padding(.horizontal, 12)
            .background(DS.surface, in: RoundedRectangle(cornerRadius: 8))
            .overlay(
                RoundedRectangle(cornerRadius: 8)
                    .strokeBorder(DS.line, lineWidth: 1))
            .disabled(store.policyPending.contains(key))
            .accessibilityElement(children: .contain)
            .accessibilityLabel(policyLabel(key))
            .accessibilityValue(entry.value.display)

        case "string":
            HStack(spacing: grid.cell) {
                TextField("default", text: stringBinding(key, entry: entry))
                    .font(DSType.command.font)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                    .frame(minWidth: 7 * grid.cell)
                Button("Save") {
                    Task {
                        await applyPolicy(
                            key, value: .string(stringDrafts[key] ?? ""))
                    }
                }
                .font(.body.weight(.semibold))
                .foregroundStyle(DS.green)
                .frame(minHeight: 44)
            }
            .padding(.horizontal, 12)
            .rowFrame(2, alignment: .leading)
            .background(DS.surface, in: RoundedRectangle(cornerRadius: 8))
            .overlay(
                RoundedRectangle(cornerRadius: 8)
                    .strokeBorder(DS.line, lineWidth: 1))
            .disabled(store.policyPending.contains(key))

        default:
            controlLabel(entry.value.display)
        }
    }

    private func controlLabel(_ text: String, chevron: Bool = false) -> some View {
        HStack(spacing: 4) {
            Text(text)
                .font(.body.weight(.semibold))
                .lineLimit(typeSize.isAccessibilitySize ? nil : 1)
                .fixedSize(horizontal: false, vertical: true)
            if chevron {
                Image(systemName: "chevron.up.chevron.down")
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(DS.inkDim)
            }
        }
        .foregroundStyle(DS.ink)
        .padding(.horizontal, 12)
        .frame(minHeight: 44)
        .background(DS.surface, in: RoundedRectangle(cornerRadius: 8))
        .overlay(
            RoundedRectangle(cornerRadius: 8)
                .strokeBorder(DS.line, lineWidth: 1))
    }

    private func policyOptionLabel(_ value: String) -> String {
        value.replacingOccurrences(of: "_", with: " ").capitalized
    }

    private func stringBinding(_ key: String, entry: PolicyEntry) -> Binding<String> {
        Binding(
            get: { stringDrafts[key] ?? entry.value.string ?? "" },
            set: { stringDrafts[key] = $0 })
    }

    private func policyMinimum(_ entry: PolicyEntry) -> Int {
        entry.bounds?.array?.first?.int ?? 1
    }

    private func policyMaximum(_ entry: PolicyEntry) -> Int {
        entry.bounds?.array?.last?.int ?? 32
    }

    private func loadPolicyIfNeeded() async {
        if store.policy.isEmpty { await reloadPolicy() }
    }

    private func resetPolicyFeedback() {
        policyFailure = nil
        policyNote = nil
    }

    private func reloadPolicy() async {
        policyFailure = nil
        await store.refreshPolicy()
        for (key, entry) in store.policy where entry.type == "string" {
            stringDrafts[key] = entry.value.string ?? ""
        }
    }

    private func applyPolicy(_ key: String, value: JSONValue) async {
        policyFailure = nil
        policyNote = nil
        switch await store.setPolicy(key, value: value) {
        case .ok:
            policyNote = "\(policyLabel(key)) saved"
            if case .string(let value) = value { stringDrafts[key] = value }
        case .info(let message):
            policyNote = message
        case .needsOverride(let message), .failed(let message):
            policyFailure = message
        }
    }

    private func policyLabel(_ key: String) -> String {
        [
            "workflow.mode": "Workflow",
            "verify.scope": "Verification",
            "admission.max_concurrent_per_repo": "Repo slots",
            "review.shadow_enabled": "Shadow review",
            "github.automerge": "Auto-merge",
            "brain.enabled": "Brain",
            "brain.mode": "Mode",
            "brain.transport": "Provider",
            "brain.model": "Fallback model",
            "brain.conversation_model": "Assistant model",
            "brain.monitor_model": "Operator model",
            "brain.effort": "Effort",
            "brain.autonomy": "Autonomy",
        ][key] ?? key
    }

    private func policyHelp(_ key: String) -> String {
        [
            "workflow.mode": "Fast skips routine checks outside guarded paths. Guarded verifies and reviews. High assurance also requires protected acceptance, scoped network access, a different-provider reviewer, local contained execution, and manual merge.",
            "verify.scope": "Run the full suite or only relevant checks.",
            "admission.max_concurrent_per_repo": "Simultaneous work allowed in one repository.",
            "review.shadow_enabled": "Run the optional extra reviewer.",
            "github.automerge": "Allow automatic merge only for repositories covered by your separate merge delegation. Explicit merge stays available when off.",
            "brain.enabled": "Let the Brain guide and watch work.",
            "brain.mode": "Interactive replies to you; monitor also watches runs.",
            "brain.transport": "Provider used by both Brain roles.",
            "brain.model": "Fallback when a role-specific model is blank.",
            "brain.conversation_model": "Model for Assistant questions. Leave blank to use the fallback.",
            "brain.monitor_model": "Model for Operator assignments. Leave blank to use the fallback.",
            "brain.effort": "Reasoning depth for new Brain turns.",
            "brain.autonomy": "Controls replies, planning, and starting approved Builds. Retries and recovery always ask you.",
        ][key] ?? ""
    }

    private func loadGitHubRepositories() async {
        repositoryFailure = nil
        repositoryNote = nil
        isLoadingGitHubRepos = true
        defer { isLoadingGitHubRepos = false }
        do {
            githubRows = try await store.githubRepositories()
            selectedGitHubRepo = githubRows.first?["slug"]?.string ?? ""
        } catch let error as APIError {
            githubRows = []
            repositoryFailure = error.message
        } catch let error as AppError {
            githubRows = []
            repositoryFailure = error.message
        } catch {
            githubRows = []
            repositoryFailure = String(describing: error)
        }
    }

    private func linkSelectedRepository() async {
        repositoryFailure = nil
        repositoryNote = nil
        switch await store.linkRepository(selectedGitHubRepo) {
        case .ok:
            repositoryNote = "\(selectedGitHubRepo) linked"
            showRepositoryLinker = false
            githubRows = []
            selectedGitHubRepo = ""
        case .info(let message):
            repositoryNote = message
        case .needsOverride(let message), .failed(let message):
            repositoryFailure = message
        }
    }

    private func save() {
        settings.baseURLString = urlDraft.isEmpty
            ? SettingsStore.defaultBaseURL : urlDraft
        settings.setToken(tokenDraft)
        settings.connection = .unknown
        store.restart()
        Task {
            await settings.testConnection()
            if isFirstRun, case .ok = settings.connection {
                dismiss()
            }
        }
    }

    private func submitConnectionDraft() {
        focusedConnectionField = nil
        guard isFirstRun, connectionDraftIsComplete,
              settings.connection != .testing else { return }
        save()
    }

    @ViewBuilder
    private var connectionRow: some View {
        switch settings.connection {
        case .unknown:
            EmptyView()
        case .testing:
            HStack(spacing: grid.cell) {
                ProgressView()
                Text("Testing connection…")
            }
            .font(DSType.narrative.font)
            .foregroundStyle(DS.inkDim)
            .accessibilityElement(children: .combine)
        case .ok(let message):
            Label(message, systemImage: "checkmark.circle.fill")
                .font(DSType.narrative.font)
                .foregroundStyle(DS.green)
        case .failed(let message):
            Label(message, systemImage: "exclamationmark.triangle.fill")
                .font(DSType.narrative.font)
                .foregroundStyle(DS.red)
                .lineSpacing(grid.bodyLineSpacing)
        }
    }

    // Quiet SF label rail, same voice as PackRow.
    private func fieldLabel(_ label: String) -> some View {
        Text(label.uppercased())
            .font(.caption2.weight(.semibold))
            .tracking(0.5)
            .foregroundStyle(DS.inkDim)
            .rowFrame(1)
            .gridPad(cols: 2)
    }

    @ViewBuilder private var saveConnectionButton: some View {
        if !isFirstRun, connectionDraftMatchesSaved,
           settings.connection != .testing {
            Label("Saved", systemImage: "checkmark.circle.fill")
                .font(DSType.narrative.font.weight(.semibold))
                .foregroundStyle(DS.green)
                .frame(minHeight: 44)
        } else {
            ActionButton(
                title: isFirstRun ? "Connect"
                    : (settings.connection == .testing ? "Saving" : "Save"),
                verb: .commit,
                busy: settings.connection == .testing
            ) {
                save()
            }
            .disabled(isFirstRun && !connectionDraftIsComplete)
            .opacity(isFirstRun && !connectionDraftIsComplete ? 0.45 : 1)
        }
    }

    private var connectionDraftMatchesSaved: Bool {
        guard settings.isConfigured else { return false }
        let address = urlDraft.trimmingCharacters(in: .whitespacesAndNewlines)
        let savedAddress = settings.baseURLString.trimmingCharacters(
            in: .whitespacesAndNewlines)
        return address == savedAddress && tokenDraft == settings.token
    }

    private var testConnectionButton: some View {
        ActionButton(
            title: "Test Connection",
            busy: settings.connection == .testing
        ) {
            Task {
                await settings.testConnection(
                    baseURLString: urlDraft,
                    token: tokenDraft)
            }
        }
    }

    private var connectionDraftIsComplete: Bool {
        let token = tokenDraft.trimmingCharacters(in: .whitespacesAndNewlines)
        let address = urlDraft.trimmingCharacters(in: .whitespacesAndNewlines)
        return !token.isEmpty
            && URL(string: address)?.scheme != nil
    }

    /// URL and token are machine values — the field keeps the mono voice
    /// inside a product-rounded input.
    private func field<Content: View>(@ViewBuilder content: () -> Content) -> some View {
        content()
            .font(DSType.command.font)
            .foregroundStyle(DS.ink)
            .padding(.horizontal, 12)
            .rowFrame(2, alignment: .leading)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(DS.surface, in: RoundedRectangle(cornerRadius: 11))
            .overlay(
                RoundedRectangle(cornerRadius: 11)
                    .strokeBorder(DS.line, lineWidth: 1))
            .gridPad(cols: 2, rows: 0.25)
    }
}

/// Notifications: the server's delivery rules per tier and the four notify.*
/// policies that shape them. It explains recorded rules only; nothing here
/// adds a channel or a recipient, and the policy route judges every value.
private struct NotificationSettingsSection: View {
    @Environment(SettingsStore.self) private var settings
    @Environment(\.grid) private var grid
    @Environment(\.dynamicTypeSize) private var typeSize

    @State private var preferences: NotificationPreferences?
    @State private var loadFailure: String?
    @State private var drafts: [NotificationField: String] = [:]
    @State private var refusals: [NotificationField: String] = [:]
    @State private var notes: [NotificationField: String] = [:]
    @State private var status: String?
    @State private var isSaving = false
    @FocusState private var focusedField: NotificationField?

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            if !typeSize.isAccessibilitySize {
                Text("Which events interrupt you, which wait for a summary, and when Agent OS stays quiet.")
                    .font(DSType.narrative.font)
                    .foregroundStyle(DS.inkDim)
                    .gridPad(cols: 2, rows: 1)
            }
            if let preferences {
                loaded(preferences)
            } else if let loadFailure {
                ContentUnavailableView {
                    Label("Notifications could not be loaded.",
                          systemImage: "exclamationmark.triangle")
                } description: {
                    Text(loadFailure)
                } actions: {
                    Button("Try Again") {
                        Task { await load() }
                    }
                    .buttonStyle(.borderedProminent)
                }
                .frame(maxWidth: .infinity, minHeight: 14 * grid.row)
            } else {
                Text("Loading notifications…")
                    .font(DSType.narrative.font)
                    .foregroundStyle(DS.inkDim)
                    .gridPad(cols: 2, rows: 1)
            }
        }
        .toolbar {
            ToolbarItemGroup(placement: .keyboard) {
                Spacer()
                Button("Done") { focusedField = nil }
            }
        }
        .task { await load() }
    }

    @ViewBuilder private func loaded(_ preferences: NotificationPreferences) -> some View {
        SectionHeader(title: "what reaches you")
        ForEach(preferences.tierRows, id: \.tier) { row in
            NotificationTierRow(row: row)
            HairlineDivider().gridPad(cols: 2)
        }

        SectionHeader(title: "quiet hours and summaries")
        Text(preferences.quietStatus)
            .font(DSType.narrative.font)
            .foregroundStyle(DS.ink)
            .fixedSize(horizontal: false, vertical: true)
            .gridPad(cols: 2, rows: 0.5)
            .accessibilityIdentifier("notify-quiet-status")
        ForEach(NotificationField.allCases, id: \.self) { field in
            NotificationFieldRow(
                field: field,
                text: Binding(
                    get: { drafts[field] ?? field.read(preferences) },
                    set: { drafts[field] = $0 }),
                refusal: refusals[field],
                note: notes[field],
                focus: $focusedField)
        }

        ActionButton(title: "Save", verb: .commit, busy: isSaving) {
            Task { await save() }
        }
        .accessibilityIdentifier("notify-save")
        .gridPad(cols: 2, rows: 0.5)
        if let status {
            Text(status)
                .font(DSType.caption.font.weight(.semibold))
                .foregroundStyle(refusals.isEmpty ? DS.green : DS.red)
                .gridPad(cols: 2, rows: 0.25)
                .accessibilityIdentifier("notify-status")
        }
    }

    private func load() async {
        guard let client = settings.makeClient() else {
            loadFailure = "Connect to Agent OS first."
            return
        }
        loadFailure = nil
        do {
            let read = try await NotificationPreferencesAPI.load(client)
            show(read, keeping: [:])
        } catch let error as APIError {
            loadFailure = error.message
        } catch {
            loadFailure = "Try again in a moment."
        }
    }

    /// Fresh fields from the latest read, except what the owner typed into
    /// a refused field, which stays so it can be corrected.
    private func show(
        _ read: NotificationPreferences, keeping kept: [NotificationField: String]
    ) {
        preferences = read
        drafts = Dictionary(uniqueKeysWithValues: NotificationField.allCases.map {
            ($0, kept[$0] ?? $0.read(read))
        })
    }

    private func save() async {
        guard let preferences, let client = settings.makeClient() else { return }
        focusedField = nil
        let entered = drafts
        let writes = NotificationPolicyWrite.changed(entered, from: preferences)
        guard !writes.isEmpty else {
            status = "Nothing changed."
            return
        }
        isSaving = true
        defer { isSaving = false }
        let outcome = await NotificationPreferencesAPI.save(writes, using: client)
        let reread = try? await NotificationPreferencesAPI.load(client)
        let latest = NotificationPreferences.afterSave(
            acknowledged: outcome.acknowledgedPreferences(from: preferences), reread: reread)
        show(latest, keeping: entered.filter { outcome.refusals[$0.key] != nil })
        refusals = outcome.refusals
        notes = outcome.notes
        status = outcome.status
    }
}

/// One tier: whether it interrupts, how quiet hours treat it, where it
/// arrives. Rules the owner cannot turn off are stated, never toggled.
private struct NotificationTierRow: View {
    let row: NotificationPreferences.TierRow
    @Environment(\.grid) private var grid

    var body: some View {
        VStack(alignment: .leading, spacing: grid.row / 3) {
            HStack(alignment: .firstTextBaseline, spacing: grid.cell) {
                Text(row.tier)
                    .font(DSType.stage.font)
                    .foregroundStyle(DS.ink)
                Spacer(minLength: grid.cell)
                Text(row.mode)
                    .font(.footnote.weight(.semibold))
                    .foregroundStyle(DS.inkDim)
            }
            fact("Delivery", row.delivery)
            fact("Quiet hours", row.quiet)
            fact("Arrives in", row.arrives)
            ForEach(row.always, id: \.self) { text in
                Label(text, systemImage: "lock.fill")
                    .font(DSType.caption.font)
                    .foregroundStyle(DS.ink)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityLabel("Always on. \(text)")
            }
        }
        .gridPad(cols: 2, rows: 0.75)
        .accessibilityElement(children: .contain)
    }

    @ViewBuilder private func fact(_ label: String, _ text: String) -> some View {
        if !text.isEmpty {
            VStack(alignment: .leading, spacing: 2) {
                Text(label.uppercased())
                    .font(.caption2.weight(.semibold))
                    .tracking(0.5)
                    .foregroundStyle(DS.inkDim)
                Text(text)
                    .font(DSType.caption.font)
                    .foregroundStyle(DS.ink)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .accessibilityElement(children: .combine)
        }
    }
}

/// LABEL over field, the hint below, and a refusal beside the field it
/// refused while the entered text stays in place.
private struct NotificationFieldRow: View {
    let field: NotificationField
    @Binding var text: String
    let refusal: String?
    let note: String?
    var focus: FocusState<NotificationField?>.Binding
    @Environment(\.grid) private var grid

    var body: some View {
        VStack(alignment: .leading, spacing: grid.row / 4) {
            Text(field.label.uppercased())
                .font(.caption2.weight(.semibold))
                .tracking(0.5)
                .foregroundStyle(DS.inkDim)
                .accessibilityHidden(true)
            TextField(field.placeholder, text: $text)
                .font(DSType.command.font)
                .foregroundStyle(DS.ink)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
                .keyboardType(field.isNumber ? .numberPad : .asciiCapable)
                .focused(focus, equals: field)
                .submitLabel(.done)
                .onSubmit { focus.wrappedValue = nil }
                .accessibilityLabel(field.label)
                .accessibilityIdentifier("notify-\(field.name)")
                .padding(.horizontal, 12)
                .rowFrame(2, alignment: .leading)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(DS.surface, in: RoundedRectangle(cornerRadius: 11))
                .overlay(
                    RoundedRectangle(cornerRadius: 11)
                        .strokeBorder(refusal == nil ? DS.line : DS.red, lineWidth: 1))
            Text(field.hint)
                .font(.footnote)
                .foregroundStyle(DS.inkDim)
                .fixedSize(horizontal: false, vertical: true)
            if let refusal {
                Label(refusal, systemImage: "exclamationmark.triangle.fill")
                    .font(DSType.caption.font)
                    .foregroundStyle(DS.red)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("notify-\(field.name)-message")
            } else if let note {
                Text(note)
                    .font(DSType.caption.font)
                    .foregroundStyle(DS.inkDim)
                    .accessibilityIdentifier("notify-\(field.name)-message")
            }
        }
        .gridPad(cols: 2, rows: 0.5)
    }
}
