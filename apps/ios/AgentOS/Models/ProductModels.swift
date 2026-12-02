import Foundation

// Product read and write wire contracts shared by the app and the native
// contract-test target. Required properties intentionally remain non-optional:
// a server response that drops one fails decoding instead of silently erasing
// Product content.
nonisolated struct ProductRepository: Codable, Sendable, Equatable {
    var root: String?
    var slug: String?
}

nonisolated struct ProductWorkPage: Codable, Sendable, Equatable {
    var work: [ProductWork]
    var pagination: ProductCursorPagination
}

nonisolated struct ProductCursorPagination: Codable, Sendable, Equatable {
    var limit: Int
    var returned: Int
    var total: Int
    var truncated: Bool
    var nextCursor: String?
}

nonisolated struct ProductWorkCreateBody: Encodable, Sendable {
    var text: String
    var repoRoot: String
    var tags: [String] = []
}

nonisolated struct ProductWork: Codable, Sendable, Equatable, Identifiable {
    var workId: String
    var title: String
    var repository: ProductRepository
    var status: String
    var statusLabel: String
    var updatedAt: String?
    var relatedBuilds: [ProductRelatedBuild]
    var attention: NotificationPayload?
    var id: String { workId }
}

nonisolated struct ProductWorkDetail: Codable, Sendable, Equatable, Identifiable {
    var workId: String
    var title: String
    var repository: ProductRepository
    var status: String
    var statusLabel: String
    var updatedAt: String?
    var relatedBuilds: [ProductRelatedBuild]
    var revision: ProductWorkRevision
    var content: ProductWorkContent
    var handoff: ProductWorkHandoff
    var suggestions: [ProductWorkSuggestion]?
    var undoAvailable: Bool?
    var canvasUndoAvailable: Bool?
    var id: String { workId }
}

nonisolated struct ProductWorkSourceRef: Codable, Sendable, Equatable {
    var id: String
    var type: String?
    var digest: String?
}

nonisolated struct ProductWorkSuggestion: Codable, Sendable, Equatable, Identifiable {
    var id: String
    var text: String
    var questionPrompt: String
    var anchor: String?
    var sourceRef: ProductWorkSourceRef?
}

nonisolated struct ProductAcceptedSuggestion: Codable, Sendable, Equatable, Identifiable {
    var id: String
    var text: String
    var sourceRef: ProductWorkSourceRef?
    var anchor: String?
}

nonisolated struct ProductWorkSuggestionBody: Encodable, Sendable {
    var baseRevisionDigest: String
}

nonisolated struct ProductWorkSuggestionAcceptance: Decodable, Sendable {
    var work: ProductWorkDetail
    var undoAvailable: Bool
}

nonisolated struct ProductWorkHandoff: Codable, Sendable, Equatable {
    var eligible: Bool
    var revision: ProductWorkRevision
    var repository: ProductRepository
}

nonisolated struct ProductWorkHandleBody: Encodable, Sendable {
    var revisionDigest: String
}

nonisolated struct ProductWorkHandleResponse: Decodable, Sendable {
    var status: String?
    var jobId: String?
    var conversationId: String?
    var workId: String?
    var build: ProductRelatedBuild?
}

nonisolated struct ProductWorkRevision: Codable, Sendable, Equatable {
    var id: String
    var digest: String
    var number: Int
    var updatedAt: String?
}

nonisolated struct ProductWorkContent: Codable, Sendable, Equatable {
    var format: String
    var sections: [ProductWorkSection]
    var draftQuestion: String
    var canvas: ProductWorkCanvas
    var constraints: [String]
    var acceptedSuggestions: [ProductAcceptedSuggestion]
    var references: [JSONValue]
    var canvasChanges: ProductCanvasChanges?
}

/// Canvas item ids that changed against the previous revision, using the
/// server's moved, added, removed and annotated rules.
nonisolated struct ProductCanvasChanges: Codable, Sendable, Equatable {
    var previousRevisionNumber: Int?
    var moved: [String]
    var added: [String]
    var removed: [String]
    var annotated: [String]
}

nonisolated struct ProductWorkSection: Codable, Sendable, Equatable {
    var heading: String
    var body: String?
    var items: [String]?
}

nonisolated struct ProductWorkCanvas: Codable, Sendable, Equatable {
    var view: String
    var items: [ProductWorkCanvasItem]
}

nonisolated struct ProductWorkCanvasItem: Codable, Sendable, Equatable, Identifiable {
    var id: String
    var x: Int
    var y: Int
    var note: String? = nil
}

nonisolated struct ProductWorkRevisionContent: Encodable, Sendable {
    var draftQuestion: String?
    var canvas: ProductWorkCanvas?
}

nonisolated struct ProductWorkRevisionBody: Encodable, Sendable {
    var baseRevisionDigest: String
    var content: ProductWorkRevisionContent
    var actor = "brian"
}

nonisolated struct ProductRelatedBuild: Codable, Sendable, Equatable, Identifiable {
    var buildId: String
    var title: String
    var status: String
    var statusLabel: String
    var updatedAt: String?
    var attention: NotificationPayload?
    var id: String { buildId }
    var apiID: String {
        buildId.hasPrefix("build-") ? String(buildId.dropFirst(6)) : buildId
    }
}

nonisolated struct ProductBuildPage: Codable, Sendable, Equatable {
    var builds: [ProductBuild]
    var pagination: ProductCursorPagination
}

nonisolated struct ProductBuild: Codable, Sendable, Equatable, Identifiable {
    var id: String
    var title: String
    var repository: ProductRepository
    var state: String
    var stateDetail: String
    var needsYou: Bool
    var updatedAt: String?
    var sourceWorkId: String?
}

nonisolated struct ProductBuildDetail: Codable, Sendable, Equatable, Identifiable {
    var id: String
    var title: String
    var repository: ProductRepository
    var state: String
    var stateDetail: String
    var needsYou: Bool
    var updatedAt: String?
    var sourceWorkId: String?
    var sourceWork: ProductBuildSourceWork?
    var currentAction: ProductBuildAction?
    var chronology: [ProductBuildMilestone]
    var proofSpine: [ProductProofStep]
    var outcomeReceipt: ProductOutcomeReceipt?
    var resultAction: ProductResultAction?
    var recovery: ProductRecovery?
    var intentTrace: ProductIntentTrace?
}

nonisolated struct ProductBuildSourceWork: Codable, Sendable, Equatable {
    var id: String
    var title: String?
}

nonisolated struct ProductIntentTrace: Codable, Sendable, Equatable {
    var version: Int
    var missionId: String
    var status: String
    var supersededBy: String?
    var sourceRefs: [ProductTraceReference]
    var interpretationDelta: ProductInterpretationDelta
    var criteria: [ProductIntentCriterion]
    var missingLinks: [String]
    var delivery: [String: ProductTraceClaim]?
    var ownerAcceptance: ProductOwnerAcceptance?
    var verificationFollowup: ProductVerificationFollowup?
}

nonisolated struct ProductVerificationFollowup: Codable, Sendable, Equatable {
    var label: String
    var repoRoot: String
    var text: String
    var description: String
}

nonisolated struct ProductOwnerAcceptance: Codable, Sendable, Equatable {
    var status: String
    var eligible: Bool
    var resultDigest: String
    var label: String
    var description: String
}

nonisolated struct ProductTraceReference: Codable, Sendable, Equatable, Identifiable {
    var id: String
    var type: String
    var role: String
    var label: String
    var href: String
    var nativeDeepLink: String
}

nonisolated struct ProductInterpretationDelta: Codable, Sendable, Equatable {
    var status: String
    var sourceText: String?
    var acceptedGoal: String?
    var sourceRevision: ProductSourceRevision?
}

nonisolated struct ProductSourceRevision: Codable, Sendable, Equatable {
    var status: String
    var recordedId: String
    var currentId: String
}

nonisolated struct ProductIntentCriterion: Codable, Sendable, Equatable, Identifiable {
    var id: String
    var number: Int
    var criterion: String
    var status: String
    var coverageScope: String
    var acceptedVia: ProductCriterionAcceptance
    var affected: ProductCriterionAffected
    var claims: [String: ProductTraceClaim]
    var criterionEvidenceRefs: [ProductTraceReference]
    var missionEvidenceRefs: [ProductTraceReference]
    var missingLinks: [String]
    var classification: String?
    var label: String?
    var required: Bool?
    var proofRequirement: ProductCriterionProof?
}

nonisolated struct ProductCriterionProof: Codable, Sendable, Equatable, Identifiable {
    var label: String
    var instruction: String
    var criterion: String
    var number: Int
    var id: String { criterion }
}

nonisolated struct ProductCriterionAcceptance: Codable, Sendable, Equatable {
    var missionId: String
    var missionDigest: String?
    var baseCommit: String?
}

nonisolated struct ProductCriterionAffected: Codable, Sendable, Equatable {
    var plannedPaths: [String]
    var observedFiles: [String]
    var status: String?
}

nonisolated struct ProductTraceClaim: Codable, Sendable, Equatable {
    var status: String
    var evidenceRefs: [String]
}

nonisolated struct ProductBuildAction: Codable, Sendable, Equatable {
    var decisionId: String
    var title: String
    var question: String?
    var whyNow: String?
    var options: [String]
    var optionEffects: [String: String]
    var `default`: String?
}

nonisolated struct ProductBuildMilestone: Codable, Sendable, Equatable, Identifiable {
    var at: String?
    var label: String
    var detail: String
    var id: String { "\(at ?? "undated")-\(label)" }
}

nonisolated struct ProductProofStep: Codable, Sendable, Equatable, Identifiable {
    var key: String
    var title: String
    var status: String
    var summary: String?
    var id: String { key }
}

nonisolated struct ProductOutcomeReceipt: Codable, Sendable, Equatable {
    var asked: String?
    var delivered: String?
    var deliveryUrl: String?
}

nonisolated struct ProductResultAction: Codable, Sendable, Equatable {
    var kind: String
    var label: String
    var url: String
}

nonisolated struct ProductRecovery: Codable, Sendable, Equatable {
    var reason: String?
    var hint: String?
    var action: String?
    var explanation: ProductRecoveryExplanation?
}

nonisolated struct ProductRecoveryExplanation: Codable, Sendable, Equatable {
    var category: String?
    var whatHappened: String?
    var safeWork: String?
    var needsAttention: String?
    var nextAction: ProductRecoveryNextAction?
    var retryRepeats: String?
    var diagnostic: ProductRecoveryDiagnostic?
}

nonisolated struct ProductRecoveryNextAction: Codable, Sendable, Equatable {
    var kind: String?
    var action: String?
    var label: String?
    var decisionId: String?
    var repeatable: Bool?
}

nonisolated struct ProductRecoveryDiagnostic: Codable, Sendable, Equatable {
    var code: String?
    var recordedReason: String?
    var recoveryAction: String?
    var evidence: [ProductRecoveryEvidence]?
}

nonisolated struct ProductRecoveryEvidence: Codable, Sendable, Equatable, Identifiable {
    var kind: String?
    var label: String?
    var url: String?
    var reference: String?
    var id: String { "\(kind ?? "evidence")-\(url ?? reference ?? label ?? "")" }
}

nonisolated struct ProductLibraryPage: Codable, Sendable, Equatable {
    var knowledge: [ProductKnowledge]
    var visuals: [ProductVisual]
    var pagination: ProductLibraryPagination
}

nonisolated struct ProductLibraryPagination: Codable, Sendable, Equatable {
    var limit: Int
    var returned: Int
    var truncated: Bool
}

nonisolated struct ProductKnowledge: Codable, Sendable, Equatable, Identifiable {
    var id: String
    var statement: String
    var sourceStatement: String?
    var detail: String
    var category: String
    var repository: ProductRepository
    var tags: [String]
    var recordedAt: String?
    var provenance: ProductKnowledgeProvenance?
}

nonisolated struct ProductKnowledgeProvenance: Codable, Sendable, Equatable {
    var creator: String?
    var sourceId: String?
    var sourceType: String?
    var sourceBuildId: String?
}

nonisolated struct ProductVisual: Codable, Sendable, Equatable, Identifiable {
    var id: String
    var title: String
    var description: String?
    var digest: String?
    var acceptedAt: String?
    var sourceWork: ProductVisualSource?
    var sourceBuild: ProductVisualSource?
    var proof: ProductVisualProof?
}

nonisolated struct ProductVisualSource: Codable, Sendable, Equatable {
    var id: String?
    var title: String?
}

nonisolated struct ProductVisualProof: Codable, Sendable, Equatable {
    var reached: [String]
    var levels: [ProductVisualProofLevel]
}

nonisolated struct ProductVisualProofLevel: Codable, Sendable, Equatable, Identifiable {
    var key: String
    var label: String
    var status: String
    var id: String { key }
}
