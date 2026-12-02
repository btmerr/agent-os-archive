import Foundation

/// Humanization skin between live data and the instrument (fresh-eyes
/// review F2–F5, F8, F12/F13). Raw machine strings never reach a
/// screen: ULIDs and digests render prefix-8, repos render by name,
/// timestamps render local + relative, token counts abbreviate.
nonisolated enum Format {

    /// Shorten every bare ULID inside prose to its prefix-8
    /// ("lease held by 01KXVTEB1NBTWXX8E7J…" → "lease held by 01KXVTEB").
    static func shorteningULIDs(_ text: String) -> String {
        text.replacingOccurrences(
            of: #"\b([0-9A-HJKMNP-TV-Z]{8})[0-9A-HJKMNP-TV-Z]{18}\b"#,
            with: "$1",
            options: .regularExpression)
    }

    /// Repo root path → its registry slug ("/data/agentos/repositories/0"
    /// → "btmerr/agent-os"). A path the registry never named keeps its
    /// last segment ("…/T/tmp7q_er9xg/agent-os-v1" → "agent-os-v1").
    /// Full paths live one layer down, behind copy.
    static func repoName(_ path: String?) -> String {
        guard let path, !path.isEmpty else { return "?" }
        if let slug = repositorySlugIndex.slug(for: path) { return slug }
        return path.split(separator: "/").last.map(String.init) ?? path
    }

    /// Every registry root and alias → its trimmed slug, so screens that
    /// only hold a path still read a numbered core checkout as its slug.
    /// Off-host rows are indexed too: their roots still label by slug.
    static let repositorySlugIndex = RepositorySlugIndex()

    /// Replace the slug index from the full registry, off-host rows included.
    static func indexRepositorySlugs(_ rows: [JSONValue]) {
        var slugs: [String: String] = [:]
        for row in rows {
            let slug = (row["slug"]?.string ?? "").trimmingCharacters(
                in: .whitespacesAndNewlines)
            guard !slug.isEmpty else { continue }
            let root = row["root"]?.string ?? ""
            let aliases = row["aliases"]?.array?.compactMap(\.string) ?? []
            for member in [root] + aliases
            where !member.isEmpty && slugs[member] == nil {
                slugs[member] = slug
            }
        }
        repositorySlugIndex.replace(slugs)
    }

    /// Repository registry rows → one picker choice per lowercased slug.
    /// Core checkouts live at opaque paths ("…/repositories/0"), so the
    /// slug is the name; every root and alias sharing it filters as one.
    /// A row without a slug stands alone, labelled by its last segment.
    /// Rows tagged `on_this_host: false` belong to another host's checkout
    /// and are not focusable here, so they never become a choice.
    static func repositoryChoices(_ rows: [JSONValue]) -> [RepositoryChoice] {
        var choices: [RepositoryChoice] = []
        var indexBySlug: [String: Int] = [:]
        for row in rows where row["on_this_host"] != .bool(false) {
            guard let root = row["root"]?.string, !root.isEmpty else {
                continue
            }
            let aliases = row["aliases"]?.array?.compactMap(\.string) ?? []
            let members = [root] + aliases.filter { !$0.isEmpty }
            let slug = (row["slug"]?.string ?? "").trimmingCharacters(
                in: .whitespacesAndNewlines)
            if !slug.isEmpty, let index = indexBySlug[slug.lowercased()] {
                for member in members
                where !choices[index].roots.contains(member) {
                    choices[index].roots.append(member)
                }
                continue
            }
            if !slug.isEmpty { indexBySlug[slug.lowercased()] = choices.count }
            var unique: [String] = []
            for member in members where !unique.contains(member) {
                unique.append(member)
            }
            choices.append(RepositoryChoice(
                label: slug.isEmpty ? repoName(root) : slug,
                root: root,
                roots: unique))
        }
        return choices
    }

    /// "sha256:<64 hex>" → "sha256:8c4ae44c" — prefix-8, scheme kept.
    static func digestShort(_ digest: String?) -> String? {
        guard let digest, !digest.isEmpty else { return nil }
        if let colon = digest.firstIndex(of: ":") {
            let hex = digest[digest.index(after: colon)...]
            return "\(digest[..<colon]):\(hex.prefix(8))"
        }
        return String(digest.prefix(8))
    }

    /// Parse the graph's complete ISO-8601 timestamp, including fractional
    /// seconds and numeric offsets. Never discard the represented instant.
    static func parseISO(_ raw: String?) -> Date? {
        guard let raw else { return nil }
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let date = formatter.date(from: raw) { return date }
        formatter.formatOptions = [.withInternetDateTime]
        return formatter.date(from: raw)
    }

    /// Operator-local wall clock, honoring the system's 12/24-hour choice.
    static func timeHM(_ date: Date) -> String {
        let formatter = DateFormatter()
        formatter.locale = .current
        formatter.calendar = .current
        formatter.timeZone = .current
        formatter.timeStyle = .short
        formatter.dateStyle = .none
        return formatter.string(from: date)
    }

    /// Provenance timestamp in the device's locale and time zone. Detail
    /// surfaces need a stable date, not an opaque ISO transport value.
    static func dateTime(_ raw: String?) -> String? {
        guard let date = parseISO(raw) else { return nil }
        let formatter = DateFormatter()
        formatter.locale = .current
        formatter.calendar = .current
        formatter.timeZone = .current
        formatter.dateStyle = .medium
        formatter.timeStyle = .short
        return formatter.string(from: date)
    }

    /// Human-facing provenance labels shared with the Work web Library.
    /// Transport values stay unchanged in the model and Original record.
    static func knowledgeSourceType(_ raw: String) -> String {
        switch raw.lowercased() {
        case "manual": return "Added manually"
        case "mission", "build": return "Build"
        case "review": return "Review"
        case "decision": return "Decision"
        default: return humanLabel(raw)
        }
    }

    static func creator(_ raw: String) -> String {
        raw.lowercased() == "agent-os" ? "Agent OS" : humanLabel(raw)
    }

    private static func humanLabel(_ raw: String) -> String {
        raw.replacingOccurrences(of: "-", with: " ")
            .replacingOccurrences(of: "_", with: " ")
            .split(separator: " ")
            .map { $0.prefix(1).uppercased() + $0.dropFirst() }
            .joined(separator: " ")
    }

    /// Review F5 voice: "just now" · "41m ago" · "today 17:26" ·
    /// "yesterday 17:26" · "18 jul" (+ year when it differs). Small
    /// clock skew (future dates) collapses into "just now".
    static func relative(_ raw: String?, now: Date = Date()) -> String? {
        guard let date = parseISO(raw) else { return nil }
        let seconds = now.timeIntervalSince(date)
        if seconds < 90 { return "just now" }
        if seconds < 3600 { return "\(Int(seconds / 60))m ago" }
        let calendar = Calendar.current
        if calendar.isDateInToday(date) { return "today \(timeHM(date))" }
        if calendar.isDateInYesterday(date) {
            return "yesterday \(timeHM(date))"
        }
        let formatter = DateFormatter()
        formatter.locale = .current
        formatter.calendar = calendar
        formatter.timeZone = .current
        formatter.setLocalizedDateFormatFromTemplate("dMMM")
        var out = formatter.string(from: date)
        if !calendar.isDate(date, equalTo: now, toGranularity: .year) {
            out += " \(calendar.component(.year, from: date))"
        }
        return out
    }

    /// 999 → "999" · 57513 → "57.5k" · 17712345 → "17.7M".
    static func tok(_ count: Int) -> String {
        let n = Double(count)
        if count >= 1_000_000 { return trimmed(n / 1_000_000) + "M" }
        if count >= 1_000 { return trimmed(n / 1_000) + "k" }
        return String(count)
    }

    private static func trimmed(_ value: Double) -> String {
        let s = String(format: "%.1f", value)
        return s.hasSuffix(".0") ? String(s.dropLast(2)) : s
    }

    /// "$0.00" — dollar-prefixed, two places.
    static func usd(_ amount: Double) -> String {
        String(format: "$%.2f", amount)
    }
}

/// Lock-guarded root/alias → slug map. Format is nonisolated, so labels
/// render from any isolation while the store refills it on the main actor.
nonisolated final class RepositorySlugIndex: @unchecked Sendable {
    private let lock = NSLock()
    private var slugs: [String: String] = [:]

    func slug(for path: String) -> String? {
        lock.lock()
        defer { lock.unlock() }
        return slugs[path]
    }

    func replace(_ fresh: [String: String]) {
        lock.lock()
        defer { lock.unlock() }
        slugs = fresh
    }
}

/// One row of the project picker: a repository slug and every root that
/// answers to it. `root` is the canonical root focus fetches with.
nonisolated struct RepositoryChoice: Equatable, Hashable, Sendable {
    let label: String
    let root: String
    var roots: [String]
}
