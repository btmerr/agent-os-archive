import Foundation
import Observation

nonisolated struct AppError: Error, Equatable, Sendable {
    var message: String
}

/// Explicit lifecycle for one mission's detail fetch, keyed by mission ID.
/// Replaces inferring "is this loaded" from which MissionDetail optional
/// fields happen to be non-nil — a summary-shaped stand-in and a genuinely
/// loaded detail are no longer the same type, so there is nothing left to
/// infer.
nonisolated enum MissionDetailState: Equatable, Sendable {
    case notLoaded
    case loading
    case loaded(MissionDetail)
    case failed(AppError)
}

/// One store, MainActor by default isolation. Refresh is event-driven:
/// a /events long-poll loop while the scene is active (never with an
/// empty cursor), a 5s housekeeping tick for planning jobs, a 30s
/// safety refresh, pull-to-refresh everywhere.
@Observable
final class AppStore {
    private static let liveUpdatesUnavailable =
        "Live updates are unavailable. Pull to refresh."
    private static let liveUpdatesPartial =
        "Some live updates couldn’t be read by this version of the app. Refreshed everything instead."
    let settings: SettingsStore

    enum BrainReachability: Equatable {
        /// No status has ever been read this session.
        case unknown
        /// `brainStatus` is a fresh read.
        case live
        /// `brainStatus` is the last successful read; the latest read failed.
        case stale(String)
        /// No status has ever been read and the latest read failed.
        case unreachable(String)

        var isCurrent: Bool { self == .live }
    }

    // State
    var decisions: [Decision] = []
    var missions: [MissionSummary] = []
    /// Detail is deliberately not part of the paginated summary array: a
    /// compact refresh/load-more must never be able to overwrite or discard
    /// a mission's already-loaded detail, and an off-page deep-link detail
    /// fetch must never be able to touch pagination order or count.
    var missionDetails: [String: MissionDetailState] = [:]
    var missionPagination: MissionPagination?
    var missionPageError: AppError?
    var isLoadingMoreMissions = false
    var jobs: [PlanningJob] = []
    var backlog: [RawNode] = []
    var hasLoadedDecisions = false
    var decisionsError: AppError?
    var hasLoadedJobs = false
    var jobsError: AppError?
    var hasLoadedBacklog = false
    var backlogError: AppError?
    var doctor: JSONValue?
    var brainStatus: JSONValue?
    var brainThread: BrainThread?
    var brainError: AppError?
    /// Whether `brainStatus` describes the Brain right now. "Brain off" is
    /// only true when a fresh status says so; a fetch that failed leaves
    /// the last-known status marked stale, and a Brain never reached is
    /// unknown — neither of those is a stopped Brain.
    var brainReachability: BrainReachability = .unknown
    /// Every registry row, off-host rows included. Each change refills the
    /// Format slug index so any screen labels a root or alias by its slug.
    var repositories: [JSONValue] = [] {
        didSet { Format.indexRepositorySlugs(repositories) }
    }
    var hasLoadedRepositories = false
    var repositoryRegistryError: AppError?
    var selectedRepositoryRoot =
        UserDefaults.standard.string(forKey: "agentos.projectFocus") ?? "" {
        didSet {
            UserDefaults.standard.set(
                selectedRepositoryRoot, forKey: "agentos.projectFocus")
        }
    }
    var roles: [RolePreset] = []
    var policy: [String: PolicyEntry] = [:]
    var policyError: AppError?
    var policyPending: Set<String> = []
    var engineMixOptions = EngineMixOptions(
        planning: ["codex"], execution: ["codex"], review: [])
    var streams: [String: [String]] = [:]
    var lastError: AppError?
    var isRefreshing = false
    var pending: Set<String> = []
    var arrival: DeepLink?
    /// Production agentos://decision/<id> route target for the Builds surface.
    /// BuildsView resolves the owning mission and sets this; ProductBuildDetailView
    /// opens the review sheet and clears it. Lives on the store so sticky
    /// navigationDestination views still observe warm re-routes.
    var pendingReviewDecisionID: String?

    private var eventTask: Task<Void, Never>?
    private var housekeepingTask: Task<Void, Never>?
    private var refreshRequestedWhileBusy = false
    private var cursor = ""
    private var missionRequestGeneration = 0
    private var missionCollectionRepositoryRoot = ""
    private var repairedRepositoryRoots: [String: String] = [:]

    init(settings: SettingsStore) {
        self.settings = settings
    }

    // MARK: Derived

    var projectMissions: [MissionSummary] {
        guard !selectedRepositoryRoot.isEmpty else { return missions }
        let roots = Set(
            selectedRepositoryChoice?.roots ?? [selectedRepositoryRoot])
        return missions.filter { roots.contains(missionRepositoryRoot($0)) }
    }

    var activeMissions: [MissionSummary] {
        projectMissions.filter {
            !$0.isTerminal && $0.renderedState != "DRAFT_READY"
        }
    }

    var reviewMissions: [MissionSummary] {
        projectMissions.filter { $0.renderedState == "DRAFT_READY" }
    }

    var historyMissions: [MissionSummary] {
        projectMissions.filter {
            $0.isTerminal && $0.renderedState != "DRAFT_READY"
        }
    }

    var attentionCount: Int {
        decisions.count + reviewMissions.count
    }

    var hasMoreMissions: Bool {
        missionPagination?.hasMore == true
            && !(missionPagination?.nextCursor ?? "").isEmpty
    }

    var loadedMissionCount: Int {
        min(
            projectMissions.count,
            missionPagination?.total ?? projectMissions.count)
    }

    var missionCountSummary: String? {
        guard let total = missionPagination?.total else { return nil }
        return "loaded \(loadedMissionCount) of \(total)"
    }

    /// A failed initial page is not an empty mission collection. Keep this
    /// separate from later pagination failures so screens never pair an error
    /// with a false "nothing here" claim.
    var missionCollectionUnavailable: Bool {
        missions.isEmpty && missionPagination == nil && lastError != nil
    }

    /// Canonical selectable roots come only from the repository registry.
    /// Mission and backlog roots may be managed aliases, not owner choices.
    var knownRepos: [String] {
        var seen = Set<String>()
        var out: [String] = []
        for root in repositories.compactMap({ $0["root"]?.string })
        where !root.isEmpty && seen.insert(root).inserted {
            out.append(root)
        }
        return out
    }

    /// Picker rows: one per repository slug, so numbered core checkouts
    /// read as their slug and same-slug roots collapse into one focus.
    var repositoryChoices: [RepositoryChoice] {
        Format.repositoryChoices(repositories)
    }

    var selectedRepositoryChoice: RepositoryChoice? {
        guard !selectedRepositoryRoot.isEmpty else { return nil }
        let choices = repositoryChoices
        return choices.first { $0.root == selectedRepositoryRoot }
            ?? choices.first { $0.roots.contains(selectedRepositoryRoot) }
    }

    var selectedProjectLabel: String {
        guard !selectedRepositoryRoot.isEmpty else { return "All projects" }
        return selectedRepositoryChoice?.label
            ?? selectedRepositoryRoot.split(separator: "/").last
                .map(String.init) ?? selectedRepositoryRoot
    }

    /// The loaded detail for a mission, if any has been fetched. Sourced
    /// only from `missionDetails` — never from the paginated summary list —
    /// so a caller can never mistake a bounded list row for a full detail.
    func mission(_ id: String) -> MissionDetail? {
        if case .loaded(let detail) = missionDetails[id] { return detail }
        return nil
    }

    func missionDetail(_ id: String) -> MissionDetailState {
        missionDetails[id] ?? .notLoaded
    }

    private func missionRepositoryRoot(_ mission: MissionSummary) -> String {
        mission.repository?.root ?? ""
    }

    private func canonicalRepositoryIdentity(
        matching candidate: String
    ) -> (root: String, isAlias: Bool)? {
        let normalized = candidate.trimmingCharacters(
            in: .whitespacesAndNewlines)
        guard !normalized.isEmpty else { return nil }
        for repository in repositories {
            guard let root = repository["root"]?.string, !root.isEmpty else {
                continue
            }
            if root == normalized { return (root, false) }
            let aliases = repository["aliases"]?.array?.compactMap(\.string) ?? []
            if aliases.contains(normalized) { return (root, true) }
        }
        return nil
    }

    private func canonicalRepositoryRoot(matching candidate: String) -> String? {
        canonicalRepositoryIdentity(matching: candidate)?.root
    }

    /// Persisted focus predates canonical repository identity. Repair it
    /// before using it as a fetch or submission boundary.
    private func repairRepositorySelection() {
        guard !selectedRepositoryRoot.isEmpty else { return }
        let previous = selectedRepositoryRoot
        let identity = canonicalRepositoryIdentity(matching: previous)
        let repaired =
            identity?.root
            ?? knownRepos.first
            ?? ""
        if identity?.isAlias == true, repaired != previous {
            repairedRepositoryRoots[previous] = repaired
        }
        selectedRepositoryRoot = repaired
    }

    private func repositoryRootForSubmission(_ requested: String) -> String {
        let normalized = requested.trimmingCharacters(
            in: .whitespacesAndNewlines)
        return canonicalRepositoryRoot(matching: normalized)
            ?? repairedRepositoryRoots[normalized]
            ?? normalized
    }

    // MARK: Lifecycle

    func becomeActive() {
        guard eventTask == nil else { return }
        cursor = ULID.lowerBound(Date())
        Task { await refreshAll() }
        eventTask = Task { await eventLoop() }
        housekeepingTask = Task { await housekeepingLoop() }
    }

    func resignActive() {
        eventTask?.cancel()
        housekeepingTask?.cancel()
        eventTask = nil
        housekeepingTask = nil
    }

    /// After Settings changes the client, restart loops against it.
    func restart() {
        resignActive()
        becomeActive()
    }

    // MARK: Refresh

    func refreshAll() async {
        if isRefreshing {
            refreshRequestedWhileBusy = true
            while isRefreshing && !Task.isCancelled {
                try? await Task.sleep(for: .milliseconds(25))
            }
            guard !Task.isCancelled, refreshRequestedWhileBusy else { return }
            refreshRequestedWhileBusy = false
            await refreshAll()
            return
        }
        guard let client = settings.makeClient() else { return }
        isRefreshing = true
        defer { isRefreshing = false }
        missionRequestGeneration += 1
        let missionGeneration = missionRequestGeneration
        let requestedRepositoryRoot = selectedRepositoryRoot
        async let decisionsFetch: Result<[Decision], Error> =
            Self.fetchListResult(client, "decisions")
        async let missionsFetch = Self.fetchMissionPage(
            client, repositoryRoot: requestedRepositoryRoot)
        async let jobsFetch: Result<[PlanningJob], Error> =
            Self.fetchListResult(client, "jobs")
        async let backlogFetch: Result<[RawNode], Error> =
            Self.fetchListResult(client, "backlog")
        async let brainStatusFetch: Result<JSONValue, Error> =
            Self.fetchResult(client, "brain/status")
        async let brainThreadFetch: BrainThread? = try? await client.get("brain/thread")
        async let reposFetch = Self.fetchRepositoryList(client)
        let (decisionResult, initialPageResult, jobsResult, backlogResult,
             brainStatusResult, bt, repositoryResult) = await (
            decisionsFetch, missionsFetch, jobsFetch, backlogFetch,
            brainStatusFetch, brainThreadFetch, reposFetch)
        let bs = try? brainStatusResult.get()
        var pageResult = initialPageResult
        switch repositoryResult {
        case .success(let linked):
            hasLoadedRepositories = true
            repositoryRegistryError = nil
            repairedRepositoryRoots = [:]
            repositories = linked
            repairRepositorySelection()
            let explicitAliasWasRepaired =
                repairedRepositoryRoots[requestedRepositoryRoot]
                == selectedRepositoryRoot
            if missionGeneration == missionRequestGeneration,
               selectedRepositoryRoot != requestedRepositoryRoot,
               !explicitAliasWasRepaired {
                // An unknown durable/custom focus is not a server alias. The
                // parallel request used its old scope, so replace that result
                // with the newly selected canonical scope.
                pageResult = await Self.fetchMissionPage(
                    client, repositoryRoot: selectedRepositoryRoot)
            }
        case .failure(let error):
            hasLoadedRepositories = true
            repositoryRegistryError = AppError(
                message: "Repositories couldn’t be loaded. "
                    + Self.pageErrorMessage(error))
        }
        let decisionsSucceeded: Bool
        switch decisionResult {
        case .success(let fresh):
            decisions = fresh
            decisionsError = nil
            decisionsSucceeded = true
        case .failure(let error):
            decisionsError = AppError(
                message: "Decisions couldn’t be loaded. "
                    + Self.pageErrorMessage(error))
            decisionsSucceeded = false
        }
        hasLoadedDecisions = true

        let jobsSucceeded: Bool
        switch jobsResult {
        case .success(let fresh):
            jobs = fresh
            jobsError = nil
            jobsSucceeded = true
        case .failure(let error):
            jobsError = AppError(
                message: "Planning activity couldn’t be loaded. "
                    + Self.pageErrorMessage(error))
            jobsSucceeded = false
        }
        hasLoadedJobs = true

        let backlogSucceeded: Bool
        switch backlogResult {
        case .success(let fresh):
            backlog = fresh
            backlogError = nil
            backlogSucceeded = true
        case .failure(let error):
            backlogError = AppError(
                message: "Backlog couldn’t be loaded. "
                    + Self.pageErrorMessage(error))
            backlogSucceeded = false
        }
        hasLoadedBacklog = true

        var missionsFailure: String?
        switch pageResult {
        case .success(let page) where missionGeneration == missionRequestGeneration:
            // Keep already loaded older rows and exact deep-link detail, with
            // the fresh first page winning duplicates and ordering.
            if missionCollectionRepositoryRoot == selectedRepositoryRoot {
                missions = mergeMissionRows(page.missions, missions)
            } else {
                missions = page.missions
                missionCollectionRepositoryRoot = selectedRepositoryRoot
            }
            missionPagination = page.pagination
            missionPageError = nil
        case .failure(let error)
        where missionGeneration == missionRequestGeneration:
            // A missions failure must be VISIBLE — swallowing it into an
            // empty list is how the paginated-envelope change went unnoticed.
            if (error as? DecodingError) != nil {
                missionsFailure = "Missions data needs a newer version of this app."
            } else {
                let availableContext = if bs != nil {
                    "Current Brain status is still available below."
                } else if brainStatus != nil {
                    "Last-known Brain status remains below."
                } else {
                    ""
                }
                missionsFailure = [
                    "Mission list couldn’t be loaded.",
                    availableContext,
                    Self.pageErrorMessage(error),
                ].filter { !$0.isEmpty }.joined(separator: " ")
            }
        case .success, .failure:
            break
        }
        recordBrainStatus(brainStatusResult)
        if let bt { brainThread = bt }
        if let missionsFailure {
            lastError = AppError(message: missionsFailure)
        } else if !decisionsSucceeded, !jobsSucceeded, !backlogSucceeded {
            lastError = AppError(
                message: "Agent OS couldn’t be reached. Check the server address and your network.")
        } else if decisionsSucceeded {
            lastError = nil
        }
        if roles.isEmpty, let r: [RolePreset] = await Self.fetchList(client, "roles") {
            roles = r
        }
        if let options: EngineMixOptions = try? await client.get("engine-mix") {
            engineMixOptions = options
        }
    }

    private nonisolated static func fetchList<T: Decodable & Sendable>(
        _ client: APIClient, _ path: String
    ) async -> [T]? {
        try? await client.getList(path)
    }

    private nonisolated static func fetchListResult<T: Decodable & Sendable>(
        _ client: APIClient, _ path: String
    ) async -> Result<[T], Error> {
        do { return .success(try await client.getList(path)) }
        catch { return .failure(error) }
    }

    private nonisolated static func fetchRepositoryList(
        _ client: APIClient
    ) async -> Result<[JSONValue], Error> {
        do { return .success(try await client.getList("repos")) }
        catch { return .failure(error) }
    }

    private nonisolated static func fetchMissionPage(
        _ client: APIClient, cursor: String? = nil,
        repositoryRoot: String = ""
    ) async -> Result<MissionPage, Error> {
        do {
            var query = ["projection": "compact", "limit": "20"]
            if let cursor, !cursor.isEmpty { query["cursor"] = cursor }
            if !repositoryRoot.isEmpty { query["repo_root"] = repositoryRoot }
            return .success(
                try await client.get(
                    "missions",
                    query: query)
            )
        }
        catch { return .failure(error) }
    }

    func loadMoreMissions() async {
        guard !isRefreshing, !isLoadingMoreMissions, hasMoreMissions,
              let nextCursor = missionPagination?.nextCursor,
              let client = settings.makeClient() else { return }
        let generation = missionRequestGeneration
        isLoadingMoreMissions = true
        missionPageError = nil
        defer { isLoadingMoreMissions = false }

        switch await Self.fetchMissionPage(
            client, cursor: nextCursor,
            repositoryRoot: selectedRepositoryRoot
        ) {
        case .success(let page) where generation == missionRequestGeneration:
            missions = mergeMissionRows(missions, page.missions)
            missionPagination = page.pagination
        case .failure(let error) where generation == missionRequestGeneration:
            missionPageError = AppError(
                message: "Couldn’t load older missions: \(Self.pageErrorMessage(error))")
        case .success, .failure:
            // A first-page refresh superseded this request. Its cursor and
            // rows are authoritative; silently discard the stale tail.
            break
        }
    }

    /// Refresh the first page before retrying so an invalid or expired cursor
    /// cannot trap the operator in a loop that repeats the same bad request.
    func retryMissionPagination() async {
        await refreshAll()
        if hasMoreMissions { await loadMoreMissions() }
    }

    func focusRepository(_ repositoryRoot: String) async {
        let normalized = repositoryRoot.trimmingCharacters(
            in: .whitespacesAndNewlines)
        let canonical = normalized.isEmpty
            ? ""
            : canonicalRepositoryRoot(matching: normalized)
                ?? knownRepos.first
                ?? ""
        guard canonical != selectedRepositoryRoot else { return }
        selectedRepositoryRoot = canonical
        missionCollectionRepositoryRoot = canonical
        missionRequestGeneration += 1
        let generation = missionRequestGeneration
        missions = []
        missionPagination = nil
        missionPageError = nil
        guard let client = settings.makeClient() else { return }
        switch await Self.fetchMissionPage(
            client, repositoryRoot: canonical
        ) {
        case .success(let page) where generation == missionRequestGeneration:
            missions = page.missions
            missionPagination = page.pagination
            missionPageError = nil
        case .failure(let error) where generation == missionRequestGeneration:
            missionPageError = AppError(
                message: "Couldn’t load \(selectedProjectLabel): "
                    + Self.pageErrorMessage(error))
        case .success, .failure:
            break
        }
    }

    private nonisolated static func pageErrorMessage(_ error: Error) -> String {
        if let apiError = error as? APIError {
            if apiError.isMissingRoute {
                return "Update the Agent OS server, then try again."
            }
            return apiError.message
        }
        if error is DecodingError {
            return "response shape not understood (update the app?)"
        }
        return "request failed"
    }

    /// Populates only `missionDetails[id]` — never the paginated `missions`
    /// array. An off-page (deep-linked) mission's detail must never insert
    /// into, reorder, or change the count of the summary list or its cursor.
    func refreshMission(_ id: String) async {
        guard let client = settings.makeClient() else { return }
        // A background refetch (live tick, event touch) must not flash a
        // spinner over data already on screen — only an unseen mission
        // starts from `.loading`.
        if case .loaded = missionDetails[id] ?? .notLoaded {} else {
            missionDetails[id] = .loading
        }
        guard let detail: MissionDetail = try? await client.get("missions/\(id)") else {
            if case .loaded = missionDetails[id] ?? .notLoaded {} else {
                missionDetails[id] = .failed(
                    AppError(message: "Mission detail couldn’t be loaded."))
            }
            return
        }
        missionDetails[id] = .loaded(detail)
    }

    func refreshDecisions() async {
        guard let client = settings.makeClient() else { return }
        switch await Self.fetchListResult(client, "decisions") as Result<[Decision], Error> {
        case .success(let fresh):
            decisions = fresh
            decisionsError = nil
        case .failure(let error):
            decisionsError = AppError(
                message: "Decisions couldn’t be loaded. "
                    + Self.pageErrorMessage(error))
        }
        hasLoadedDecisions = true
    }

    func refreshJobs() async {
        guard let client = settings.makeClient() else { return }
        switch await Self.fetchListResult(client, "jobs") as Result<[PlanningJob], Error> {
        case .success(let fresh):
            jobs = fresh
            jobsError = nil
        case .failure(let error):
            jobsError = AppError(
                message: "Planning activity couldn’t be loaded. "
                    + Self.pageErrorMessage(error))
        }
        hasLoadedJobs = true
    }

    func refreshDoctor() async {
        guard let client = settings.makeClient() else { return }
        async let doctorFetch: JSONValue? = try? await client.get("doctor")
        async let burnFetch: JSONValue? = try? await client.get("burn")
        let (freshDoctor, freshBurn) = await (doctorFetch, burnFetch)

        // Each read has its own failure boundary. A weak-link failure must not
        // erase the other response or the last-known value from a prior refresh.
        var report = freshDoctor ?? doctor
        let usage = freshBurn ?? doctor?["usage"]
        if let usage {
            if let current = report, case .object(var fields) = current {
                fields["usage"] = usage
                report = .object(fields)
            } else if report == nil {
                // On first load, a doctor failure must not hide a successful
                // burn response. SYSTEM can still render usage on its own.
                report = .object(["usage": usage])
            }
        }
        doctor = report
    }

    /// Policy is loaded only when the operator opens Settings. It is not part
    /// of the global refresh fan-out and cannot slow the work surfaces.
    func refreshPolicy() async {
        guard let client = settings.makeClient() else {
            policyError = AppError(message: "Connect to Agent OS first.")
            return
        }
        do {
            let fresh: [String: PolicyEntry] = try await client.get("policy")
            policy = fresh
            policyError = nil
        } catch let error as APIError {
            policyError = AppError(message: Self.policyLoadErrorMessage(error))
        } catch {
            policyError = AppError(
                message: "Settings couldn’t be loaded. Check the server address and your network.")
        }
    }

    private nonisolated static func policyLoadErrorMessage(
        _ error: APIError
    ) -> String {
        if error.isMissingRoute {
            return "Settings couldn’t be loaded. Update the Agent OS server, then try again."
        }
        if error.code == "decode_error" {
            return "Settings data needs a newer version of this app."
        }
        if error.httpStatus == 401 || error.httpStatus == 403 {
            return "The agent token wasn’t accepted. Check Connection, then try again."
        }
        if error.httpStatus == 0 {
            return "Settings couldn’t be loaded. Check the server address and your network."
        }
        return error.detail
            ?? "Settings couldn’t be loaded. Try again."
    }

    /// Refresh only the dedicated Brain surface. Conversation polling must
    /// never fan out into missions, doctor, backlog, and planning work.
    func refreshBrain() async {
        guard let client = settings.makeClient() else {
            brainError = AppError(message: "Connect to Agent OS first.")
            return
        }
        async let statusFetch: Result<JSONValue, Error> =
            Self.fetchResult(client, "brain/status")
        async let threadFetch: BrainThread = client.get("brain/thread")
        let statusResult = await statusFetch
        recordBrainStatus(statusResult)
        do {
            brainThread = try await threadFetch
            if case .success = statusResult { brainError = nil }
        } catch let error as APIError {
            brainError = AppError(message: error.message)
        } catch {
            brainError = AppError(message: String(describing: error))
        }
    }

    private static func fetchResult<T: Decodable>(
        _ client: APIClient, _ path: String
    ) async -> Result<T, Error> {
        do { return .success(try await client.get(path)) } catch { return .failure(error) }
    }

    /// Fresh status replaces the old one and is live. A failed fetch keeps
    /// what was known and says so; it never turns into "Brain off".
    private func recordBrainStatus(_ result: Result<JSONValue, Error>) {
        switch result {
        case .success(let status):
            brainStatus = status
            brainReachability = .live
        case .failure(let error):
            let message = (error as? APIError)?.message ?? String(describing: error)
            brainReachability = brainStatus == nil
                ? .unreachable(message) : .stale(message)
            if brainStatus == nil || brainError == nil {
                brainError = AppError(message: message)
            }
        }
    }

    func refreshStream(missionID: String) async {
        guard let client = settings.makeClient() else { return }
        if let lines = await client.missionStream(missionID: missionID) {
            streams[missionID] = lines
        }
    }

    // MARK: Event loop

    private func eventLoop() async {
        var backoff: Double = 1
        var failures = 0
        while !Task.isCancelled {
            guard let client = settings.makeClient() else {
                try? await Task.sleep(for: .seconds(2))
                continue
            }
            do {
                let page = try await client.longPollEvents(since: cursor)
                failures = 0
                backoff = 1
                if lastError?.message == Self.liveUpdatesUnavailable {
                    lastError = nil
                }
                // The server's continuation stands even when every row on
                // the page was unreadable; advancing from readable rows
                // alone would re-request the same page forever.
                cursor = page.continuation(from: cursor)
                if page.dropped > 0 {
                    // Rows this version can't read may name missions we
                    // would otherwise never refresh: reconcile everything.
                    lastError = AppError(message: Self.liveUpdatesPartial)
                    await refreshAll()
                } else if lastError?.message == Self.liveUpdatesPartial {
                    lastError = nil
                }
                let touched = Set(page.events.compactMap(\.missionId))
                if !touched.isEmpty, page.dropped == 0 {
                    for id in touched { await refreshMission(id) }
                    await refreshDecisions()
                }
            } catch {
                if Task.isCancelled { break }
                failures += 1
                if failures >= 3 {
                    lastError = AppError(message: Self.liveUpdatesUnavailable)
                }
                try? await Task.sleep(for: .seconds(backoff))
                backoff = min(backoff * 2, 30)
            }
        }
    }

    /// 5s tick: poll jobs while any is queued/running; full refresh
    /// every 30s as the safety net for planning-side changes (decisions
    /// and jobs produce no run events).
    private func housekeepingLoop() async {
        var tick = 0
        while !Task.isCancelled {
            try? await Task.sleep(for: .seconds(5))
            if Task.isCancelled { break }
            tick += 1
            if tick % 6 == 0 {
                await refreshAll()
            } else if jobs.contains(where: \.isActive) {
                await refreshJobs()
                await refreshDecisions()
            }
        }
    }

    // MARK: Actions (every POST idempotency-keyed, actor "brian")

    enum ActionOutcome: Equatable {
        case ok
        case info(String)
        case needsOverride(String)
        case failed(String)
    }

    private struct AnswerBody: Encodable {
        var choice: String
        var actor = "brian"
        var overridePreflight: Bool?
        var preflightOverrideReason: String?
    }

    private struct ApproveBody: Encodable {
        var digest: String
        var baseCommit: String
        var actor = "brian"
        var overridePreflight: Bool?
        var preflightOverrideReason: String?
    }

    private struct IdeaBody: Encodable {
        var text: String
        var repoRoot: String
        var engine: String?
        var executionEngine: String?
        var reviewEngine: String?
        var role: String?
        var tags: [String]?
        var actor = "brian"
    }

    private struct PlanBody: Encodable {
        var engine: String
        var executionEngine: String?
        var reviewEngine: String?
        var role: String?
        var actor = "brian"
    }

    private struct RetireIdeaBody: Encodable {
        var reason: String
        var actor = "brian"
    }

    private struct BrainMessageBody: Encodable {
        var message: String
        var mode: String
        var parentTurnID: String?
        var agentRole: String
    }
    private struct RepositoryLinkBody: Encodable { var slug: String }
    private struct PolicyBody: Encodable {
        var value: JSONValue
        var actor = "brian"
    }

    /// A focused policy edit updates only its returned registry entry. Avoid a
    /// full cockpit refresh for a one-control settings change.
    func setPolicy(_ key: String, value: JSONValue) async -> ActionOutcome {
        guard let client = settings.makeClient() else {
            return .failed("Connect to Agent OS first.")
        }
        policyPending.insert(key)
        defer { policyPending.remove(key) }
        do {
            let entry: PolicyEntry = try await client.post(
                "policy/\(key)", body: PolicyBody(value: value))
            policy[key] = entry
            policyError = nil
            return .ok
        } catch let error as APIError {
            return .failed(error.message)
        } catch {
            return .failed(String(describing: error))
        }
    }

    func sendBrainMessage(
        _ message: String, mode: String = "message",
        parentTurnID: String? = nil, agentRole: String
    ) async -> ActionOutcome {
        guard let client = settings.makeClient() else {
            return .failed("Connect to Agent OS first.")
        }
        let trimmed = message.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return .failed("Write a message first.") }
        let operatorMessage = agentRole == "operator"
        let pendingKey = operatorMessage
            ? "brain-operator-message" : "brain-assistant-message"
        pending.insert(pendingKey)
        defer { pending.remove(pendingKey) }

        let accepted: JSONValue
        do {
            accepted = try await client.post(
                "brain/message", body: BrainMessageBody(
                    message: trimmed, mode: mode,
                    parentTurnID: parentTurnID, agentRole: agentRole))
        } catch let error as APIError {
            return .failed(error.message)
        } catch {
            return .failed(String(describing: error))
        }

        if ["follow_up", "steer"].contains(
                accepted["classification"]?.string ?? "") {
            if let fresh: BrainThread = try? await client.get("brain/thread") {
                brainThread = fresh
                brainError = nil
            }
            let queued = accepted["queue_state"]?.string == "queued"
            if accepted["classification"]?.string == "steer" {
                return .info(queued
                    ? "Approach change queued until the current Build finishes."
                    : "Approach change recorded. Brain can consider it now.")
            }
            return .info(queued
                ? "Follow-up queued until the current Build finishes."
                : "Follow-up recorded. Brain can use it now.")
        }

        // A repository switch rebuilds both roles at the new root. Status and
        // thread must change together: a thread for the new repository under
        // the old repository's dashboard is a half-moved screen.
        if accepted["classification"]?.string == "repository_assignment" {
            await refreshBrain()
            let repository = accepted["repository"]?.string
                ?? accepted["repo_root"]?.string ?? ""
            return .info(
                accepted["changed"]?.boolValue == false
                    ? "Brain is already on \(repository)."
                    : "Brain moved to \(repository).")
        }

        // Goal commands are complete when their durable acknowledgement is
        // recorded. Only Assistant chat waits for a model reply.
        let ownerTurnID = accepted["turn_id"]?.string
        let immediateBrainID = accepted["acknowledgement_id"]?.string
            ?? accepted["event_id"]?.string
        if ownerTurnID == nil, immediateBrainID != nil {
            if let fresh: BrainThread = try? await client.get("brain/thread") {
                brainThread = fresh
                brainError = nil
            }
            return .ok
        }
        guard let ownerTurnID else {
            return .failed(
                "Brain accepted the message without a turn ID. Pull to refresh before retrying.")
        }

        // The message is durable once POST succeeds. A response counts only
        // when it derives from this exact owner turn; unrelated Operator
        // activity can never masquerade as the Assistant's reply.
        for _ in 0..<24 where !Task.isCancelled {
            do {
                let fresh: BrainThread = try await client.get("brain/thread")
                brainThread = fresh
                brainError = nil
                if fresh.assistant.entries.contains(where: {
                    !$0.isOwner && $0.inReplyTo == ownerTurnID
                }) {
                    return .ok
                }
            } catch let error as APIError {
                brainError = AppError(message: error.message)
                return .info(
                    "Message recorded. Live updates are unavailable; pull to refresh.")
            } catch {
                brainError = AppError(message: String(describing: error))
                return .info(
                    "Message recorded. Live updates are unavailable; pull to refresh.")
            }
            try? await Task.sleep(for: .milliseconds(750))
        }
        return .info("Message recorded. Brain is still working.")
    }

    func linkRepository(_ slug: String) async -> ActionOutcome {
        await perform("repo-link") { client in
            var job: JSONValue = try await client.post(
                "repos/link", body: RepositoryLinkBody(slug: slug))
            while ["queued", "cloning"].contains(job["status"]?.string ?? "") {
                try await Task.sleep(for: .milliseconds(600))
                guard let id = job["id"]?.string else { break }
                job = try await client.get("repo-jobs/\(id)")
            }
            if job["status"]?.string != "linked" {
                throw APIError(
                    httpStatus: 409,
                    code: job["error"]?["code"]?.string ?? "repository.link_failed",
                    serviceCode: nil,
                    detail: job["error"]?["detail"]?.string)
            }
        }
    }

    func githubRepositories() async throws -> [JSONValue] {
        guard let client = settings.makeClient() else {
            throw AppError(message: "Connect to Agent OS first.")
        }
        return try await client.getList("repos/github")
    }

    func answerDecision(
        _ id: String, choice: String, overridePreflight: Bool = false,
        preflightOverrideReason: String? = nil
    ) async -> ActionOutcome {
        await perform(id) { client in
            let _: JSONValue = try await client.post(
                "decisions/\(id)/answer",
                body: AnswerBody(choice: choice,
                                 overridePreflight: overridePreflight ? true : nil,
                                 preflightOverrideReason: preflightOverrideReason))
        }
    }

    /// Requires a loaded detail — never a nil-field sentinel on a possibly
    /// summary-shaped stand-in — before approving. Approve can race the
    /// detail fetch, so self-heal with one `refreshMission` before reporting
    /// not-ready; a mission that is genuinely not yet digest-bound (not
    /// SPEC_READY) still reports not-ready even once loaded.
    func approveMission(
        _ missionID: String, overridePreflight: Bool = false,
        preflightOverrideReason: String? = nil
    ) async -> ActionOutcome {
        if case .loaded = missionDetails[missionID] ?? .notLoaded {} else {
            await refreshMission(missionID)
        }
        guard case .loaded(let detail) = missionDetails[missionID] ?? .notLoaded else {
            return .failed("mission detail isn’t loaded yet — pull to refresh and try again")
        }
        guard let digest = detail.missionDigest,
              let base = detail.mission?.repository?.baseCommit else {
            return .failed("mission is missing its digest binding")
        }
        return await perform(missionID) { client in
            let _: JSONValue = try await client.post(
                "missions/\(missionID)/approve",
                body: ApproveBody(digest: digest, baseCommit: base,
                                  overridePreflight: overridePreflight ? true : nil,
                                  preflightOverrideReason: preflightOverrideReason))
        }
    }

    enum MissionCommand: String {
        case run, cancel
        case retryRun = "retry-run"
        case retryPipeline = "retry-pipeline"
        case retryDelivery = "retry-delivery"
    }

    func missionCommand(_ id: String, _ command: MissionCommand) async -> ActionOutcome {
        await perform(id) { client in
            let _: JSONValue = try await client.post(
                "missions/\(id)/\(command.rawValue)", body: EmptyBody())
        }
    }

    func queueIdea(text: String, repo: String, tags: [String]) async -> ActionOutcome {
        let repositoryRoot = repositoryRootForSubmission(repo)
        return await perform("new-idea") { client in
            let _: JSONValue = try await client.post(
                "backlog",
                body: IdeaBody(text: text, repoRoot: repositoryRoot,
                               tags: tags.isEmpty ? nil : tags))
        }
    }

    func submitIdea(
        text: String, repo: String, engine: String, role: String?,
        executionEngine: String = "auto", reviewEngine: String = "auto"
    ) async -> ActionOutcome {
        let repositoryRoot = repositoryRootForSubmission(repo)
        return await perform("new-idea") { client in
            let _: JSONValue = try await client.post(
                "ideas",
                body: IdeaBody(text: text, repoRoot: repositoryRoot, engine: engine,
                               executionEngine: executionEngine,
                               reviewEngine: reviewEngine, role: role))
        }
    }

    func planIdea(_ ideaID: String, engine: String, role: String?,
                  executionEngine: String = "auto",
                  reviewEngine: String = "auto") async -> ActionOutcome {
        await perform(ideaID) { client in
            let _: JSONValue = try await client.post(
                "backlog/\(ideaID)/plan",
                body: PlanBody(engine: engine,
                               executionEngine: executionEngine,
                               reviewEngine: reviewEngine, role: role))
        }
    }

    func retireIdea(_ ideaID: String, reason: String) async -> ActionOutcome {
        await perform(ideaID) { client in
            let _: JSONValue = try await client.post(
                "backlog/\(ideaID)/retire",
                body: RetireIdeaBody(reason: reason))
        }
    }

    func retryJob(_ id: String) async -> ActionOutcome {
        await perform(id) { client in
            let _: JSONValue = try await client.post("jobs/\(id)/retry", body: EmptyBody())
        }
    }

    func dismissJob(_ id: String) async -> ActionOutcome {
        await perform(id) { client in
            let _: JSONValue = try await client.post("jobs/\(id)/dismiss", body: EmptyBody())
        }
    }

    private func perform(
        _ pendingID: String, _ work: (APIClient) async throws -> Void
    ) async -> ActionOutcome {
        guard let client = settings.makeClient() else {
            return .failed("not configured — set server url and token in Settings")
        }
        pending.insert(pendingID)
        defer { pending.remove(pendingID) }
        do {
            try await work(client)
            await refreshAll()
            return .ok
        } catch let error as APIError {
            switch error.serviceCode {
            case "approve.verification_preflight_failed":
                return .needsOverride(error.detail ?? "verification preflight failed")
            case "decision.already_answered":
                // No refresh here: the answered card would leave the list
                // and take the settlement with it. It leaves on the next
                // refresh instead.
                return .info(Self.settlementMessage(error.settlement))
            case "approve.state_invalid":
                await refreshAll()
                return .info("already handled elsewhere — refreshed")
            default:
                return .failed(error.message)
            }
        } catch {
            return .failed(String(describing: error))
        }
    }

    /// The recorded settlement of a Decision another answer won. A field the
    /// server didn't send reads "unavailable"; delivery is never assumed.
    static func settlementMessage(_ settlement: DecisionSettlement?) -> String {
        let unavailable = "unavailable"
        let answerer = settlement?.answerer.map(Format.creator) ?? unavailable
        let channel = settlement?.channel ?? unavailable
        let answeredAt = settlement?.answeredAt.map {
            Format.dateTime($0) ?? $0
        } ?? unavailable
        let delivery = settlement?.deliveryState ?? unavailable
        return [
            "Already answered elsewhere.",
            "Answered by: \(answerer)",
            "Channel: \(channel)",
            "Answered at: \(answeredAt)",
            "Delivery state: \(delivery)",
        ].joined(separator: "\n")
    }
}
