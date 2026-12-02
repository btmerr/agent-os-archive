import Foundation

// Wire shapes differ deliberately: list rows omit repository/base, and unsent
// web drafts have no exact-lines hash until submission. Never synthesize one.
nonisolated private func validateReviewAnchor(
    decoder: Decoder, path: String, start: Int, end: Int, head: String,
    repository: String? = nil, base: String? = nil, anchor: String? = nil
) throws {
    let validHash = { (value: String, count: Int) in
        value.utf8.count == count && value.utf8.allSatisfy {
            (48...57).contains($0) || (97...102).contains($0)
        }
    }
    guard !path.isEmpty, start >= 1, end >= start, validHash(head, 40),
          repository.map({ !$0.isEmpty }) ?? true,
          base.map({ validHash($0, 40) }) ?? true,
          anchor.map({ validHash($0, 64) }) ?? true else {
        throw DecodingError.dataCorrupted(.init(
            codingPath: decoder.codingPath,
            debugDescription: "Malformed exact review anchor"))
    }
}

nonisolated struct BuildReviewThreads: Codable, Sendable, Equatable {
    var head: String
    var threads: [BuildReviewThread]
    var diff: JSONValue?
}

nonisolated struct BuildReviewDrafts: Codable, Sendable, Equatable {
    var head: String
    var drafts: [BuildReviewDraft]
}

nonisolated struct BuildReviewThread: Codable, Sendable, Equatable {
    var path: String
    var start: Int
    var end: Int
    var head: String
    var thread: String
    var anchor: String
    var body: String
    var author: String
    var excerpt: String
    var state: String
    var commentedOn: String
    var checkedAtHead: String
    var edit: String?
    var checks: [JSONValue]
    var checksStatus: String

    private enum CodingKeys: String, CodingKey {
        case path, start, end, head, thread, anchor, body, author, excerpt, state, commentedOn, checkedAtHead, edit, checks, checksStatus
    }

    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        path = try values.decode(String.self, forKey: .path)
        start = try values.decode(Int.self, forKey: .start)
        end = try values.decode(Int.self, forKey: .end)
        head = try values.decode(String.self, forKey: .head)
        thread = try values.decode(String.self, forKey: .thread)
        anchor = try values.decode(String.self, forKey: .anchor)
        body = try values.decode(String.self, forKey: .body)
        author = try values.decode(String.self, forKey: .author)
        excerpt = try values.decode(String.self, forKey: .excerpt)
        state = try values.decode(String.self, forKey: .state)
        commentedOn = try values.decode(String.self, forKey: .commentedOn)
        checkedAtHead = try values.decode(String.self, forKey: .checkedAtHead)
        edit = try values.decodeIfPresent(String.self, forKey: .edit)
        checks = try values.decode([JSONValue].self, forKey: .checks)
        checksStatus = try values.decode(String.self, forKey: .checksStatus)
        try validateReviewAnchor(
            decoder: decoder, path: path, start: start, end: end, head: head, anchor: anchor)
    }
}

nonisolated struct BuildReviewComment: Codable, Sendable, Equatable {
    var path: String
    var start: Int
    var end: Int
    var head: String
    var event: String
    var thread: String
    var repository: String
    var base: String
    var anchor: String
    var excerpt: String
    var body: String
    var author: String
    var requestId: String
    var at: Double

    private enum CodingKeys: String, CodingKey {
        case path, start, end, head, event, thread, repository, base, anchor, excerpt, body, author, requestId, at
    }

    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        path = try values.decode(String.self, forKey: .path)
        start = try values.decode(Int.self, forKey: .start)
        end = try values.decode(Int.self, forKey: .end)
        head = try values.decode(String.self, forKey: .head)
        event = try values.decode(String.self, forKey: .event)
        thread = try values.decode(String.self, forKey: .thread)
        repository = try values.decode(String.self, forKey: .repository)
        base = try values.decode(String.self, forKey: .base)
        anchor = try values.decode(String.self, forKey: .anchor)
        excerpt = try values.decode(String.self, forKey: .excerpt)
        body = try values.decode(String.self, forKey: .body)
        author = try values.decode(String.self, forKey: .author)
        requestId = try values.decode(String.self, forKey: .requestId)
        at = try values.decode(Double.self, forKey: .at)
        try validateReviewAnchor(
            decoder: decoder, path: path, start: start, end: end, head: head,
            repository: repository, base: base, anchor: anchor)
    }
}

nonisolated struct BuildReviewDraft: Codable, Sendable, Equatable {
    var path: String
    var start: Int
    var end: Int
    var head: String
    var draft: String
    var repository: String
    var base: String
    var body: String
    var author: String
    var requestId: String
    var at: Double

    private enum CodingKeys: String, CodingKey {
        case path, start, end, head, draft, repository, base, body, author, requestId, at
    }

    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        path = try values.decode(String.self, forKey: .path)
        start = try values.decode(Int.self, forKey: .start)
        end = try values.decode(Int.self, forKey: .end)
        head = try values.decode(String.self, forKey: .head)
        draft = try values.decode(String.self, forKey: .draft)
        repository = try values.decode(String.self, forKey: .repository)
        base = try values.decode(String.self, forKey: .base)
        body = try values.decode(String.self, forKey: .body)
        author = try values.decode(String.self, forKey: .author)
        requestId = try values.decode(String.self, forKey: .requestId)
        at = try values.decode(Double.self, forKey: .at)
        try validateReviewAnchor(
            decoder: decoder, path: path, start: start, end: end, head: head,
            repository: repository, base: base)
    }
}
