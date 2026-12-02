import Foundation

// MARK: - Tolerant JSON passthrough

/// Loose payloads (graph nodes, doctor, events) decode into this instead
/// of crashing. Rendering rule: views pull known keys; raw JSON on
/// screen is a design defect.
nonisolated indirect enum JSONValue: Codable, Equatable, Sendable {
    case string(String)
    case number(Double)
    case bool(Bool)
    case object([String: JSONValue])
    case array([JSONValue])
    case null

    init(from decoder: Decoder) throws {
        let container = try decoder.singleValueContainer()
        if container.decodeNil() {
            self = .null
        } else if let value = try? container.decode(Bool.self) {
            self = .bool(value)
        } else if let value = try? container.decode(Double.self) {
            self = .number(value)
        } else if let value = try? container.decode(String.self) {
            self = .string(value)
        } else if let value = try? container.decode([String: JSONValue].self) {
            self = .object(value)
        } else if let value = try? container.decode([JSONValue].self) {
            self = .array(value)
        } else {
            self = .null
        }
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.singleValueContainer()
        switch self {
        case .string(let value): try container.encode(value)
        case .number(let value): try container.encode(value)
        case .bool(let value): try container.encode(value)
        case .object(let value): try container.encode(value)
        case .array(let value): try container.encode(value)
        case .null: try container.encodeNil()
        }
    }

    subscript(key: String) -> JSONValue? {
        if case .object(let object) = self { object[key] } else { nil }
    }

    var string: String? {
        if case .string(let value) = self { value } else { nil }
    }
    var double: Double? {
        if case .number(let value) = self { value } else { nil }
    }
    var int: Int? {
        if case .number(let value) = self, value.isFinite { Int(value) } else { nil }
    }
    var boolValue: Bool? {
        if case .bool(let value) = self { value } else { nil }
    }
    var array: [JSONValue]? {
        if case .array(let value) = self { value } else { nil }
    }
    var object: [String: JSONValue]? {
        if case .object(let value) = self { value } else { nil }
    }

    /// Compact human rendering for unknown scalars/lists — never a JSON wall.
    var display: String {
        switch self {
        case .string(let value): value
        case .number(let value):
            value == value.rounded() && abs(value) < 1e15
                ? String(Int(value)) : String(value)
        case .bool(let value): value ? "on" : "off"
        case .array(let values): values.map(\.display).joined(separator: "  ")
        case .object(let object):
            object.keys.sorted().map { "\($0): \(object[$0]!.display)" }
                .joined(separator: " · ")
        case .null: "—"
        }
    }
}

/// A list that survives one malformed element instead of dropping the lot.
nonisolated struct LossyArray<Element: Decodable & Sendable>: Decodable, Sendable {
    var elements: [Element]
    /// Rows this app version could not read. Callers that advance state from
    /// the rows alone (the event cursor) must know when rows went missing.
    var dropped: Int

    init(elements: [Element] = [], dropped: Int = 0) {
        self.elements = elements
        self.dropped = dropped
    }

    init(from decoder: Decoder) throws {
        var container = try decoder.unkeyedContainer()
        var out: [Element] = []
        var lost = 0
        while !container.isAtEnd {
            if let value = try? container.decode(Element.self) {
                out.append(value)
            } else {
                // JSONValue decodes anything, so the index always advances.
                _ = try? container.decode(JSONValue.self)
                lost += 1
            }
        }
        elements = out
        dropped = lost
    }
}

extension LossyArray: Equatable where Element: Equatable {}

// MARK: - Owner settings

/// One entry from the server's typed policy registry. Settings renders only
/// the small operator-facing subset chosen by the product surface; this model
/// preserves the server metadata without duplicating policy truth in Swift.
nonisolated struct PolicyEntry: Codable, Sendable, Equatable {
    var value: JSONValue
    var defaultValue: JSONValue?
    var type: String
    var bounds: JSONValue?
    var category: String?
    var description: String?
    var riskNote: String?
    var requiresRestart: Bool?
    var safetyFloor: Bool?
    var modified: Bool?

    enum CodingKeys: String, CodingKey {
        case value
        case defaultValue = "default"
        case type, bounds, category, description, riskNote
        case requiresRestart, safetyFloor, modified
    }
}

// MARK: - Operator Brain

nonisolated struct BrainGoal: Codable, Sendable, Equatable {
    var id: String?
    var statement: String
    var status: String?
    var updatedAt: String?
}

/// Chronological owner ↔ Brain projection from `/brain/thread`.
/// Optional metadata keeps every recorded Brain event renderable without
/// turning the conversation into a raw JSON wall.
nonisolated struct BrainEntry: Codable, Sendable, Equatable, Identifiable {
    var id: String
    var role: String
    var kind: String?
    var text: String
    var summary: String?
    var reason: String?
    var actionLabel: String?
    var result: String?
    var stateLabel: String?
    var consequence: String?
    var detail: String?
    var superseded: Bool?
    var action: JSONValue?
    var target: JSONValue?
    var askFirst: Bool?
    var model: String?
    var status: String?
    var answered: Bool?
    var choice: String?
    var branchID: String?
    var branchOriginID: String?
    var branchOriginSummary: String?
    var activeBranch: Bool?
    var proposalDigest: String?
    var stateDigest: String?
    var agentRole: String?
    var brainEpoch: Int?
    var inReplyTo: String?
    var processing: Bool?

    var isOwner: Bool { role == "owner" }
}

nonisolated struct BrainBranch: Codable, Sendable, Equatable {
    var branchID: String
    var originID: String?
    var activatedAt: String?
    var proposalDigest: String?
    var stateDigest: String?
}

nonisolated struct BrainThread: Codable, Sendable, Equatable {
    var enabled: Bool
    var brainEpoch: Int?
    var roles: [String: BrainRoleThread]
    var previous: BrainPreviousHistory?

    var assistant: BrainRoleThread {
        roles["assistant"] ?? BrainRoleThread(entries: [])
    }

    var `operator`: BrainRoleThread {
        roles["operator"] ?? BrainRoleThread(entries: [])
    }
}

nonisolated struct BrainRoleThread: Codable, Sendable, Equatable {
    var goal: BrainGoal?
    var activeBranch: BrainBranch?
    var entries: [BrainEntry]
    var queuedFollowUpCount: Int?
    var queuedSteerCount: Int?
}

nonisolated struct BrainPreviousHistory: Codable, Sendable, Equatable {
    var count: Int
    var entries: [BrainEntry]
}

// MARK: - Mission

nonisolated struct Repository: Codable, Sendable, Equatable {
    var root: String?
    var baseBranch: String?
    var baseCommit: String?
    var slug: String?
}

nonisolated struct MissionLimits: Codable, Sendable, Equatable {
    var timeoutSeconds: Double?
    var maxFiles: Int?
    var maxDiffLines: Int?
}

nonisolated struct ExecutionRole: Codable, Sendable, Equatable {
    var id: String?
    var phase: String?
    var version: String?
    var label: String?
    var description: String?
    var digest: String?
}

/// Digest-bound plan / execute / review vocabulary shared with web and push.
nonisolated struct EngineMix: Codable, Sendable, Equatable {
    var planning: String?
    var execution: String?
    var executionMode: String?
    var executionFallbackReason: String?
    var review: String?
    var reviewMode: String?

    var line: String {
        let plan = planning.map { "Planning \($0)" }
            ?? "Planning not recorded"
        let execute = execution.map { engine in
            switch executionMode {
            case "auto_fallback": "Execution \(engine) (automatic fallback)"
            case "explicit": "Execution \(engine) (chosen)"
            default: "Execution \(engine)"
            }
        } ?? "Execution automatic"
        let reviewer = review.map { engine in
            reviewMode == "explicit"
                ? "Review \(engine) (chosen)" : "Review \(engine)"
        } ?? "Review independent order"
        var value = "\(plan) · \(execute) · \(reviewer)"
        if let reason = executionFallbackReason, !reason.isEmpty { value += " — \(reason)" }
        return value
    }
}

nonisolated func parseEngineMix(_ value: JSONValue?) -> EngineMix? {
    guard let value else { return nil }
    return EngineMix(
        planning: value["planning"]?.string,
        execution: value["execution"]?.string,
        executionMode: value["execution_mode"]?.string,
        executionFallbackReason: value["execution_fallback_reason"]?.string,
        review: value["review"]?.string,
        reviewMode: value["review_mode"]?.string)
}

nonisolated struct EngineMixOptions: Codable, Sendable, Equatable {
    var planning: [String]
    var execution: [String]
    var review: [String]
    var reviewIneligible: [String]?
}

nonisolated struct MissionPayload: Codable, Sendable, Equatable {
    var goal: String?
    var outcome: String?
    var expectedOutcome: String?
    var writablePaths: [String]?
    var repository: Repository?
    var verificationCommands: JSONValue?
    var network: Bool?
    var engine: String?
    var engineMix: EngineMix?
    var limits: MissionLimits?
    var executionRole: ExecutionRole?
    var delivery: JSONValue?
    var successCriteria: JSONValue?
    var includedScope: JSONValue?
    var excludedScope: JSONValue?

    /// Missions carry argv lists; packs carry strings — normalize both.
    var verificationCommandLines: [String] {
        commandLines(verificationCommands)
    }
}

/// [["python3","-m","unittest"]] or ["python3 -m unittest"] → one line each.
nonisolated func commandLines(_ value: JSONValue?) -> [String] {
    guard let items = value?.array else { return [] }
    return items.compactMap { item in
        if let line = item.string { return line }
        if let argv = item.array {
            let words = argv.compactMap(\.string)
            return words.isEmpty ? nil : words.joined(separator: " ")
        }
        return nil
    }
}

nonisolated struct EvidenceSkipSummary: Codable, Sendable, Equatable {
    var verification: Bool?
    var review: Bool?
    var reason: String?
}

nonisolated enum VerificationEvidenceState: Sendable, Equatable {
    case skipped
    case passed
    case failed
    case unknown
}

nonisolated struct EvidenceSummary: Codable, Sendable, Equatable {
    var passed: Bool?
    var commands: Int?
    var skipped: EvidenceSkipSummary?

    var verificationState: VerificationEvidenceState {
        if skipped?.verification == true {
            return .skipped
        }
        switch passed {
        case true:
            return .passed
        case false:
            return .failed
        case nil:
            return .unknown
        }
    }
}

nonisolated struct NodeReference: Codable, Sendable, Equatable, Identifiable {
    var id: String
    var type: String
    var label: String
}

nonisolated struct Admission: Codable, Sendable, Equatable {
    var status: String
    var kind: String?
    var provisional: Bool?
    var position: Int?
    var enteredAt: String?
    var waitAgeSeconds: Int?
    var reason: String?
    var holderRef: NodeReference?
}

nonisolated struct UsageSummary: Codable, Sendable, Equatable {
    var observedCostUsd: Double?
    var observedTokens: Double?
    var unknownCostRecords: Int?

    var spentLine: String? {
        guard let usd = observedCostUsd else { return nil }
        let tokens = Int(observedTokens ?? 0)
        return "\(Format.usd(usd)) · \(Format.tok(tokens)) tok so far"
    }
}

/// One bounded row from the missions collection envelope (GET /missions,
/// `projection=compact` — what AppStore actually requests). Field set is
/// re-derived from `compact_mission_page()` in agentos/server.py, not
/// guessed: it is strictly the phone-list projection, never the full
/// single-mission payload. List/row rendering (MissionRow, HistoryView)
/// reads only this type — never MissionDetail — so a summary refresh can
/// never be mistaken for a loaded detail.
nonisolated struct MissionSummary: Decodable, Sendable, Equatable, Identifiable {
    var missionId: String
    var missionRef: NodeReference?
    var state: String?
    var displayedState: String?
    var supersededBy: String?
    var merged: Bool?
    var blockedReason: String?
    var goal: String?
    var repository: Repository?
    var engine: String?
    var executionHost: String?
    var executionRole: ExecutionRole?
    var admission: Admission?
    var eventCount: Int?
    var updatedAt: String?
    var recoveryHint: MissionDetail.RecoveryHint?

    var id: String { missionId }
    var isMerged: Bool { merged == true }
    var renderedState: String? { displayedState ?? state }
    var isTerminal: Bool {
        ["DRAFT_READY", "FAILED", "MERGED", "CANCELLED"].contains(state ?? "")
    }
    var title: String { goal ?? missionId }
}

/// The authoritative single-mission shape returned by the detail route
/// (GET /missions/{id}). A populated instance only ever comes from that
/// route — never from a collection row — so every field here reflects a
/// real detail fetch, not a bounded list projection standing in for one.
nonisolated struct MissionDetail: Decodable, Sendable, Equatable, Identifiable {
    nonisolated struct StoryItem: Decodable, Sendable, Equatable {
        var at: String?
        var text: String
    }
    nonisolated struct RecoveryHint: Decodable, Sendable, Equatable {
        var recommendedAction: String?
        var reason: String
    }
    var missionId: String
    var missionRef: NodeReference?
    var repository: Repository?
    var engine: String?
    var eventCount: Int?
    var state: String?
    var displayedState: String?
    var supersededBy: String?
    var merged: Bool?
    var blockedReason: String?
    var admission: Admission?
    var goal: String?
    var createdAt: String?
    var story: [StoryItem]?
    var mission: MissionPayload?
    var missionDigest: String?
    var executionRole: ExecutionRole?
    var conversationId: String?
    var decisionId: String?
    var runId: String?
    var executionHost: String?
    var hostContext: JSONValue?
    var events: LossyArray<JSONValue>?
    var evidence: EvidenceSummary?
    var review: JSONValue?
    var pullRequestUrl: String?
    var preflight: LossyArray<JSONValue>?
    var usage: UsageSummary?
    var relatedMissions: JSONValue?
    var updatedAt: String?
    var recoveryHint: RecoveryHint?
    var outcomeReceipt: JSONValue?

    var id: String { missionId }
    var isMerged: Bool { merged == true }
    var renderedState: String? { displayedState ?? state }
    var isTerminal: Bool {
        ["DRAFT_READY", "FAILED", "MERGED", "CANCELLED"].contains(state ?? "")
    }
    var title: String { goal ?? missionId }
}

// MARK: - Mission collection envelope (GET /missions)

nonisolated struct MissionPagination: Decodable, Sendable, Equatable {
    var limit: Int?
    var returned: Int?
    var total: Int?
    var hasMore: Bool?
    var nextCursor: String?
    var truncated: Bool?
}

nonisolated struct MissionIntegrity: Decodable, Sendable, Equatable {
    var chainHealthy: Bool?
}

/// The paginated summary envelope both mission collection routes return.
/// Rows are bounded projections, not full mission views; the detail route
/// (`/missions/{id}`) still returns the complete `MissionDetail`.
nonisolated struct MissionPage: Decodable, Sendable {
    var missions: [MissionSummary]
    var pagination: MissionPagination?
    var integrity: MissionIntegrity?
}

/// Stable, first-seen-wins union for collection pages. Refresh passes the
/// fresh first page before the retained tail; load-more passes the existing
/// rows before the older page. This keeps ordering deterministic while
/// preventing cursor overlap or an exact deep-link fetch from duplicating a
/// Mission.
nonisolated func mergeMissionRows(
    _ leading: [MissionSummary], _ trailing: [MissionSummary]
) -> [MissionSummary] {
    var seen = Set<String>()
    return (leading + trailing).filter { seen.insert($0.missionId).inserted }
}

// MARK: - Decision (the evidence pack is the hero artifact)

nonisolated struct BlastRadius: Codable, Sendable, Equatable {
    var writablePaths: [String]?
    var repository: String?
    var engine: String?
    var maxFiles: Int?
    var maxDiffLines: Int?
    var network: Bool?
}

nonisolated struct EvidencePack: Codable, Sendable, Equatable {
    var proofRequirements: [ProductCriterionProof]?
    var goal: String?
    var expectedOutcome: String?
    var blastRadius: BlastRadius?
    var executionRole: ExecutionRole?
    var verificationCommands: JSONValue?
    var riskTier: String?
    var engineMix: EngineMix?

    var verificationCommandLines: [String] { commandLines(verificationCommands) }
}

nonisolated struct Decision: Decodable, Sendable, Equatable, Identifiable {
    var decisionId: String
    var decisionRef: NodeReference?
    var missionId: String?
    var missionRef: NodeReference?
    var admission: Admission?
    var title: String?
    var question: String?
    var rationale: String?
    var whyNow: String?
    var options: [String]?
    var defaultOption: String?
    var consequenceIfIgnored: String?
    var createdAt: String?
    var evidencePack: EvidencePack?
    var riskTier: String?
    var costSoFar: UsageSummary?
    // Self-explaining detail (web parity). All optional: payloads written
    // before these fields existed must still decode.
    var kind: String?
    var missionGoal: String?
    var optionLabels: [String: String]?
    var optionEffects: [String: String]?
    var prUrl: String?
    var prNumber: Int?
    var repository: String?
    var blocker: String?
    var conflicts: [String]?
    var gateCommand: String?
    var diagnostic: String?

    var id: String { decisionId }

    /// The expandable layer has content worth a tap.
    var hasDetail: Bool {
        question?.isEmpty == false || rationale?.isEmpty == false
            || missionGoal?.isEmpty == false || prUrl?.isEmpty == false
            || !(conflicts ?? []).isEmpty || gateCommand?.isEmpty == false
            || !(optionEffects ?? [:]).isEmpty
    }

    private enum CodingKeys: String, CodingKey {
        case decisionId, decisionRef, missionId, missionRef, admission, title
        case question, rationale, whyNow, options
        case defaultOption = "default"
        case consequenceIfIgnored, createdAt, evidencePack, riskTier, costSoFar
        case kind, missionGoal, optionLabels, optionEffects, prUrl, prNumber, repository
        case blocker, conflicts, gateCommand, diagnostic
    }
}

// MARK: - Decision packet (GET decisions/<id>/packet, roadmap E10)

/// The risk packet beside one open decision. Only the sections the card
/// shows are decoded, and each stays optional so an older server's packet
/// still renders what it has.
nonisolated struct DecisionPacket: Decodable, Sendable, Equatable {
    var decisionId: String?
    var expiry: PacketExpiry?
    var rule: PacketRule?
    var risk: PacketRisk?
    var riskFlags: [PacketRiskFlag]?
    var evidence: PacketEvidence?
}

nonisolated struct PacketExpiry: Decodable, Sendable, Equatable {
    var expiresAt: String?
    var answerable: Bool?
}

nonisolated struct PacketRule: Decodable, Sendable, Equatable {
    var lane: String?
    var guardedPathsMatched: [String]?
}

nonisolated struct PacketRisk: Decodable, Sendable, Equatable {
    var tier: String?
}

nonisolated struct PacketRiskFlag: Decodable, Sendable, Equatable, Hashable {
    var flag: String?
    var path: String?
    var why: String?
}

nonisolated struct PacketEvidence: Decodable, Sendable, Equatable {
    var specReadiness: SpecReadiness?
}

/// The spec gate's readiness verdict the card was raised with.
nonisolated struct SpecReadiness: Decodable, Sendable, Equatable {
    var status: String?
    var ready: Bool?
    var blockingCount: Int?
    var correctiveReply: String?
    var checks: [ReadinessCheck]?

    var summary: String {
        var parts = [ready == true ? "Ready" : ready == false ? "Not ready"
                     : (status?.capitalized ?? "Unrecorded")]
        if let checks, !checks.isEmpty { parts.append("\(checks.count) checks") }
        if let blockingCount { parts.append("\(blockingCount) blocking") }
        return parts.joined(separator: " · ")
    }
}

nonisolated struct ReadinessCheck: Decodable, Sendable, Equatable {
    var id: String?
    var status: String?
}

// MARK: - Planning jobs

nonisolated struct JobAssociation: Codable, Sendable, Equatable {
    var type: String?
    var id: String?
}

nonisolated struct JobError: Codable, Sendable, Equatable {
    var code: String?
    var detail: JSONValue?
}

nonisolated struct PlanningJob: Decodable, Sendable, Equatable, Identifiable {
    var jobId: String
    var kind: String?
    var status: String?
    var attempt: Int?
    var acceptedAt: String?
    var startedAt: String?
    var finishedAt: String?
    var elapsedSeconds: Double?
    var meta: JSONValue?
    var association: JobAssociation?
    var error: JobError?
    var retryAvailable: Bool?
    var dismissAvailable: Bool?
    var retryUnavailableReason: String?

    var id: String { jobId }
    var isActive: Bool { status == "queued" || status == "running" }
    var canRetry: Bool { status == "error" && retryAvailable == true }
    var canDismiss: Bool { status == "error" && dismissAvailable == true }
    var engineMix: EngineMix? { parseEngineMix(meta?["engine_mix"]) }
}

// MARK: - Raw graph nodes (Idea, Memory, …)

nonisolated struct RawNode: Decodable, Sendable, Equatable, Identifiable {
    var id: String
    var type: String?
    var nodeType: String?
    var createdAt: String?
    var payload: JSONValue?

    var typeName: String? { type ?? nodeType }
    var text: String? { payload?["text"]?.string }
    var repositoryRoot: String? { payload?["repository_root"]?.string }
    var tags: [String] { payload?["tags"]?.array?.compactMap(\.string) ?? [] }
}

nonisolated struct RolePreset: Decodable, Sendable, Equatable, Identifiable {
    var presetId: String?
    var phase: String?
    var version: String?
    var label: String?
    var description: String?

    var id: String { presetId ?? label ?? "role" }

    private enum CodingKeys: String, CodingKey {
        case presetId = "id"
        case phase, version, label, description
    }
}

// MARK: - Event stream

nonisolated struct EventEnvelope: Decodable, Sendable, Equatable {
    var cursor: String
    var missionId: String?
    var event: JSONValue?
}

/// One /events long-poll page. `pagination.next_cursor` is the server's
/// continuation and is valid even when every row on the page was
/// unreadable; `dropped` counts those rows so the consumer can reconcile
/// instead of describing a gap as a quiet stream.
nonisolated struct EventPage: Decodable, Sendable {
    private struct Pagination: Decodable {
        var nextCursor: String?
        var hasMore: Bool?
    }

    var events: [EventEnvelope]
    var nextCursor: String?
    var hasMore: Bool
    var dropped: Int

    private enum CodingKeys: String, CodingKey { case events, pagination }

    init(events: [EventEnvelope] = [], nextCursor: String? = nil,
         hasMore: Bool = false, dropped: Int = 0) {
        self.events = events
        self.nextCursor = nextCursor
        self.hasMore = hasMore
        self.dropped = dropped
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let rows = try container.decode(LossyArray<EventEnvelope>.self, forKey: .events)
        let pagination = try container.decodeIfPresent(Pagination.self, forKey: .pagination)
        events = rows.elements
        dropped = rows.dropped
        nextCursor = pagination?.nextCursor
        hasMore = pagination?.hasMore ?? false
    }

    /// Where the next poll should start: the server's continuation when it
    /// sent one, else the last readable row, else stay put.
    func continuation(from current: String) -> String {
        if let nextCursor, !nextCursor.isEmpty { return nextCursor }
        return events.last?.cursor ?? current
    }
}

// MARK: - ULID cursor synthesis

/// The /events long-poll must never run with an empty cursor (that scans
/// all history). Synthesize the lower bound for "now": ts<<80, Crockford
/// base32, 26 chars — matching agentos/ids.py exactly.
nonisolated enum ULID {
    private static let alphabet = Array("0123456789ABCDEFGHJKMNPQRSTVWXYZ")

    static func lowerBound(_ date: Date) -> String {
        let ms = UInt64(max(0, date.timeIntervalSince1970 * 1000))
        var value = UInt128(ms) << 80
        var chars: [Character] = []
        chars.reserveCapacity(26)
        for _ in 0..<26 {
            chars.append(alphabet[Int(value & 0x1F)])
            value >>= 5
        }
        return String(chars.reversed())
    }
}

// MARK: - Notification contract (shared with the versioned server payload)

/// The single versioned semantic notification contract shared by APNs
/// userInfo and the in-app "attention" projection on Work summaries, Work
/// detail, and related Builds (`agentos/attention.py:build_notification_payload`).
/// Decoding is tolerant of the extra target-identifier keys different
/// producers attach (`decision`/`mission_id` for Decision-sourced payloads,
/// `episode_id`/`build_id` for Work/Build-sourced payloads).
nonisolated struct NotificationPayload: Codable, Sendable, Equatable {
    static let legalControls = [
        "Review", "Revise", "Defer", "Resume", "View result",
    ]

    var contractVersion: Int
    var tier: String
    var action: String
    var reason: String
    var consequence: String
    var recommendation: String
    var affectedGoal: String
    var controls: [String]
    var title: String
    var episodeId: String?
    var buildId: String?
    var decision: String?
    var missionId: String?

    /// Controls filtered to the established legal verb set, de-duplicated
    /// and order-preserving. Defense in depth: the server already only
    /// emits legal verbs, but rendering never trusts an unrecognized one.
    var legalControlList: [String] {
        var seen = Set<String>()
        return controls.filter { Self.legalControls.contains($0) && seen.insert($0).inserted }
    }

    /// `build_id` carries the `"build-<mission id>"` product identity;
    /// native Build routes take the bare mission id (see `ProductRelatedBuild.apiID`).
    var apiBuildId: String? {
        guard let buildId, !buildId.isEmpty else { return nil }
        return buildId.hasPrefix("build-") ? String(buildId.dropFirst(6)) : buildId
    }
}

// MARK: - Deep links (agentos://decision/<id>, agentos://mission/<id>)

nonisolated enum DeepLink: Equatable, Sendable {
    case decision(String)
    case mission(String)
    case node(String)

    init?(url: URL) {
        guard url.scheme == "agentos" else { return nil }
        let kind = url.host() ?? ""
        let id = url.pathComponents.count > 1 ? url.pathComponents[1] : ""
        switch kind {
        case "decision" where !id.isEmpty: self = .decision(id)
        case "mission" where !id.isEmpty: self = .mission(id)
        case "node" where !id.isEmpty: self = .node(id)
        default: return nil
        }
    }
}
