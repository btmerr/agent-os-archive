import Foundation

/// GET notifications/preferences — `attention.notification_preferences_projection`.
/// The server's delivery rules per tier plus the four owner policies that
/// shape them. The client explains recorded rules; POST policy/<key> stays
/// the only writer and the only judge of a value.
nonisolated struct NotificationPreferences: Codable, Equatable, Sendable {
    nonisolated struct QuietHours: Codable, Equatable, Sendable {
        var window: String
        var timezone: String
        var active: Bool
        var nextBoundaryAt: Double?
    }

    nonisolated struct Summaries: Codable, Equatable, Sendable {
        var maxCount: Int
        var maxAgeSeconds: Int
    }

    nonisolated struct Delivery: Codable, Equatable, Sendable {
        var webQueue: Bool
        var pushDevices: Int
    }

    nonisolated struct EventRule: Codable, Equatable, Sendable {
        var interrupt: Bool
        var summarized: Bool
        var quietHours: String
        var holdDownSeconds: Int?
        var ownerRequiredBypassesQuietHours: Bool?
        var arrivesIn: [String]
    }

    /// Tier names are not snake case, so the snake-case decoder leaves them alone.
    nonisolated struct Events: Codable, Equatable, Sendable {
        var blocked: EventRule?
        var needsYou: EventRule?
        var fyi: EventRule?

        enum CodingKeys: String, CodingKey {
            case blocked = "BLOCKED"
            case needsYou = "NEEDS-YOU"
            case fyi = "FYI"
        }
    }

    var quietHours: QuietHours
    var summaries: Summaries
    var delivery: Delivery
    var events: Events

    /// A failed follow-up read must not undo acknowledged policy writes.
    static func afterSave(
        acknowledged: NotificationPreferences, reread: NotificationPreferences?
    ) -> NotificationPreferences {
        reread ?? acknowledged
    }

    static let tiers = ["BLOCKED", "NEEDS-YOU", "FYI"]

    func rule(for tier: String) -> EventRule? {
        switch tier {
        case "BLOCKED": events.blocked
        case "NEEDS-YOU": events.needsYou
        case "FYI": events.fyi
        default: nil
        }
    }

    // MARK: Tier explanation (agentos/web/work-notifications.js:tierRows)

    nonisolated struct TierRow: Equatable, Sendable {
        var tier: String
        var mode: String
        var delivery: String
        var quiet: String
        var arrives: String
        /// Rules the owner cannot turn off; rendered without a control.
        var always: [String]
    }

    /// One row per tier: whether it interrupts, how quiet hours treat it,
    /// where it arrives.
    var tierRows: [TierRow] {
        Self.tiers.map { tier in
            guard let rule = rule(for: tier) else {
                return TierRow(tier: tier, mode: "Not reported",
                               delivery: "Agent OS did not report this tier.",
                               quiet: "", arrives: "", always: [])
            }
            var always: [String] = []
            if tier == "BLOCKED" && rule.interrupt {
                always.append("Always interrupts. This cannot be turned off.")
            }
            if rule.ownerRequiredBypassesQuietHours == true {
                always.append("Owner-required decisions always interrupt, even in quiet hours. This cannot be turned off.")
            }
            return TierRow(
                tier: tier,
                mode: rule.interrupt ? "Interrupts" : "Summarized",
                delivery: deliveryText(rule),
                quiet: quietText(rule),
                arrives: rule.arrivesIn.map { arrivalText($0) }.joined(separator: ", "),
                always: always)
        }
    }

    var quietStatus: String {
        let quiet = quietHours
        if quiet.window.isEmpty {
            return "Quiet hours are off. Nothing waits for a quiet window."
        }
        return quiet.active
            ? "Quiet hours are on now (\(quiet.window) \(quiet.timezone))."
            : "Quiet hours are not on now. The window is \(quiet.window) \(quiet.timezone)."
    }

    static func durationText(_ seconds: Int) -> String {
        if seconds < 60 { return plural(seconds, "second") }
        if seconds % 3600 == 0 { return plural(seconds / 3600, "hour") }
        if seconds % 60 == 0 { return plural(seconds / 60, "minute") }
        return "\(plural(seconds / 60, "minute")) \(plural(seconds % 60, "second"))"
    }

    static func plural(_ count: Int, _ word: String) -> String {
        "\(count) \(word)\(count == 1 ? "" : "s")"
    }

    private func arrivalText(_ place: String) -> String {
        let devices = delivery.pushDevices
        let phones = devices > 0
            ? "to \(Self.plural(devices, "device"))" : "(no devices registered)"
        switch place {
        case "web_queue": return "Web queue"
        case "push": return "Push \(phones)"
        case "push_digest": return "Push summary \(phones)"
        default: return place
        }
    }

    private func quietText(_ rule: EventRule) -> String {
        if rule.quietHours == "bypass" { return "Ignores quiet hours." }
        let quiet = quietHours
        let window = quiet.window.isEmpty
            ? "quiet hours" : "quiet hours (\(quiet.window) \(quiet.timezone))"
        let base = rule.quietHours == "defer"
            ? "Waits until \(window) end." : "Quiet hours: \(rule.quietHours)."
        let owner = rule.ownerRequiredBypassesQuietHours == true
            ? " Owner-required decisions still interrupt." : ""
        return "\(base)\(owner)\(quiet.window.isEmpty ? " No quiet window is set." : "")"
    }

    private func deliveryText(_ rule: EventRule) -> String {
        if rule.summarized {
            let age = summaries.maxAgeSeconds != 0
                ? Self.durationText(summaries.maxAgeSeconds) : "as soon as one is waiting"
            return "Summarized: sent together after \(Self.plural(summaries.maxCount, "event")) or \(age), whichever comes first."
        }
        let hold = rule.holdDownSeconds ?? 0
        let wait = hold != 0
            ? "after waiting \(Self.durationText(hold)), unless answered first" : "right away"
        return "Interrupts \(wait)."
    }

    // MARK: Refusal copy (agentos/web/work-notifications.js:refusalText)

    /// The web screen's exact refusal text. `reached` is false only when
    /// no answer came back from Agent OS at all.
    static func refusalText(code: String?, key: String, reached: Bool = true) -> String {
        if code == "policy.quiet_hours_value" {
            return key == NotificationField.timezone.key
                ? "Not saved. Use a timezone name such as America/New_York or UTC."
                : "Not saved. Use 24-hour HH:MM-HH:MM with a different start and end, such as 22:00-07:00."
        }
        if code == "policy.type_mismatch" { return "Not saved. Enter a whole number." }
        if code == "policy.safety_floor" || code == "policy.safety_ceiling" {
            return "Not saved. That value is outside the allowed range."
        }
        if !reached { return "Not saved. Agent OS could not be reached." }
        return "Not saved. Agent OS refused this value."
    }

    static func refusalText(for error: Error, key: String) -> String {
        guard let error = error as? APIError else {
            return refusalText(code: nil, key: key, reached: false)
        }
        return refusalText(code: error.code, key: key, reached: error.httpStatus != 0)
    }
}

/// GET notification-targets/{decision|build}/{id} —
/// `decision_packet.notification_target`. Why a notified Decision is open,
/// answered or expired, read fresh from the graph; a Build target names no
/// Decision and has no state.
nonisolated struct NotificationTarget: Decodable, Equatable, Sendable {
    /// The earliest Answer, which closed the Decision.
    nonisolated struct Answer: Decodable, Equatable, Sendable {
        var choice: String?
        var approver: String?
        var channel: String?
        var answeredAt: String
    }

    /// A passed deadline (`withdrawnAt` nil) or an Agent OS withdrawal.
    nonisolated struct Expiry: Decodable, Equatable, Sendable {
        var expiresAt: String?
        var withdrawnAt: String?
        var reason: String
    }

    var buildId: String
    var decisionId: String?
    var route: String
    var open: Bool
    /// "open", "answered" or "expired" for a Decision; nil for a Build.
    var state: String?
    var answer: Answer?
    var expiry: Expiry?
}

/// The four owner policies the Notifications settings edit, in form order.
nonisolated enum NotificationField: String, CaseIterable, Sendable {
    case quietHours = "notify.quiet_hours"
    case timezone = "notify.quiet_hours_timezone"
    case digestCount = "notify.digest_max_count"
    case digestAge = "notify.digest_max_age_seconds"

    var key: String { rawValue }

    var name: String {
        switch self {
        case .quietHours: "quiet_hours"
        case .timezone: "timezone"
        case .digestCount: "digest_count"
        case .digestAge: "digest_age"
        }
    }

    var label: String {
        switch self {
        case .quietHours: "Quiet window"
        case .timezone: "Timezone"
        case .digestCount: "Summary after this many events"
        case .digestAge: "Summary after this many seconds"
        }
    }

    var placeholder: String {
        switch self {
        case .quietHours: "22:00-07:00"
        case .timezone: "America/New_York"
        case .digestCount, .digestAge: ""
        }
    }

    var hint: String {
        switch self {
        case .quietHours: "24-hour HH:MM-HH:MM, such as 22:00-07:00. Leave empty for no quiet hours."
        case .timezone: "The timezone the quiet window follows, such as America/New_York or UTC."
        case .digestCount: "FYI events are sent together once this many are waiting (1 to 100)."
        case .digestAge: "Or once the oldest waiting FYI event is this old (0 to 86400 seconds)."
        }
    }

    var isNumber: Bool { self == .digestCount || self == .digestAge }

    func read(_ preferences: NotificationPreferences) -> String {
        switch self {
        case .quietHours: preferences.quietHours.window
        case .timezone: preferences.quietHours.timezone
        case .digestCount: String(preferences.summaries.maxCount)
        case .digestAge: String(preferences.summaries.maxAgeSeconds)
        }
    }

    /// A whole number for number fields typed as digits; otherwise the
    /// trimmed text, which the server judges (and refuses for numbers).
    func policyValue(_ raw: String) -> NotificationPolicyValue {
        let text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if isNumber, !text.isEmpty, text.allSatisfy({ ("0"..."9").contains($0) }),
           let number = Int(text) {
            return .whole(number)
        }
        return .text(text)
    }
}

nonisolated enum NotificationPolicyValue: Encodable, Equatable, Sendable {
    case text(String)
    case whole(Int)

    var display: String {
        switch self {
        case .text(let value): value
        case .whole(let value): String(value)
        }
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.singleValueContainer()
        switch self {
        case .text(let value): try container.encode(value)
        case .whole(let value): try container.encode(value)
        }
    }
}

/// One POST policy/<key> the Notifications settings may send.
nonisolated struct NotificationPolicyWrite: Equatable, Sendable {
    var field: NotificationField
    var value: NotificationPolicyValue

    var path: String { "policy/\(field.key)" }

    /// Only fields whose entered value differs from the last read, in form order.
    static func changed(
        _ entered: [NotificationField: String], from preferences: NotificationPreferences
    ) -> [NotificationPolicyWrite] {
        NotificationField.allCases.compactMap { field -> NotificationPolicyWrite? in
            let value = field.policyValue(entered[field] ?? field.read(preferences))
            return value.display == field.read(preferences)
                ? nil : NotificationPolicyWrite(field: field, value: value)
        }
    }
}

nonisolated struct NotificationSaveOutcome: Equatable, Sendable {
    var refusals: [NotificationField: String] = [:]
    var notes: [NotificationField: String] = [:]
    var attempted = 0
    var savedValues: [NotificationField: NotificationPolicyValue] = [:]

    func acknowledgedPreferences(from previous: NotificationPreferences) -> NotificationPreferences {
        var saved = previous
        for (field, value) in savedValues {
            switch (field, value) {
            case (.quietHours, .text(let window)): saved.quietHours.window = window
            case (.timezone, .text(let timezone)): saved.quietHours.timezone = timezone
            case (.digestCount, .whole(let count)): saved.summaries.maxCount = count
            case (.digestAge, .whole(let age)): saved.summaries.maxAgeSeconds = age
            default: break
            }
        }
        return saved
    }

    var status: String {
        if refusals.isEmpty { return "Saved." }
        if refusals.count == attempted { return "Not saved." }
        return "\(NotificationPreferences.plural(refusals.count, "value")) not saved. The rest are saved."
    }
}

nonisolated enum NotificationPreferencesAPI {
    nonisolated private struct PolicyBody: Encodable {
        var value: NotificationPolicyValue
    }

    static func load(_ client: APIClient) async throws -> NotificationPreferences {
        try await client.get("notifications/preferences")
    }

    /// Posts each write in order; one refusal never stops the others.
    static func save(
        _ writes: [NotificationPolicyWrite], using client: APIClient
    ) async -> NotificationSaveOutcome {
        var outcome = NotificationSaveOutcome(attempted: writes.count)
        for write in writes {
            do {
                let saved: JSONValue = try await client.post(
                    write.path, body: PolicyBody(value: write.value))
                outcome.savedValues[write.field] = write.value
                if let recorded = saved["value"] {
                    if let text = recorded.string {
                        outcome.savedValues[write.field] = .text(text)
                    } else if let number = recorded.int {
                        outcome.savedValues[write.field] = .whole(number)
                    }
                    let value = recorded.string ?? recorded.int.map { String($0) } ?? ""
                    if value != write.value.display {
                        outcome.notes[write.field] = "Saved as \(value), the nearest allowed value."
                    }
                }
            } catch {
                outcome.refusals[write.field] = NotificationPreferences.refusalText(
                    for: error, key: write.field.key)
            }
        }
        return outcome
    }
}
