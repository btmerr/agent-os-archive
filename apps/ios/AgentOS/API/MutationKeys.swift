import CryptoKit
import Foundation

/// One `Idempotency-Key` per user intent, held until the server answers.
///
/// A POST whose response is lost (transport failure, 5xx) may already have
/// committed. Retrying it with a fresh key would ask the server to do it
/// again; retrying with the same key makes the server replay its original
/// answer instead (`docs/AGENT_API.md`, "Idempotency"). The intent is the
/// route plus the canonical body bytes, so an identical tap after a lost
/// response reuses the pending key, while a genuinely new intent — or the
/// same intent after a definitive answer — mints a new one.
///
/// Pending keys persist in `UserDefaults` so an app termination between the
/// lost response and the retry still resolves to one effect. Keys older than
/// `maxAge` are discarded: by then the user has inspected live state and a
/// replay would describe a stale world.
nonisolated final class PendingMutationKeys: Sendable {
    static let shared = PendingMutationKeys(
        defaults: .standard, defaultsKey: "agentos.pendingMutationKeys")

    private struct Entry: Codable {
        var key: String
        var at: Date
    }

    // UserDefaults is thread-safe; every access is also serialized by `lock`.
    nonisolated(unsafe) private let defaults: UserDefaults
    private let defaultsKey: String
    private let maxAge: TimeInterval
    private let lock = NSLock()

    init(defaults: UserDefaults, defaultsKey: String,
         maxAge: TimeInterval = 24 * 60 * 60) {
        self.defaults = defaults
        self.defaultsKey = defaultsKey
        self.maxAge = maxAge
    }

    /// Stable identity for one intent: the route and the exact body bytes.
    static func intent(route: String, body: Data) -> String {
        var hasher = SHA256()
        hasher.update(data: Data(route.utf8))
        hasher.update(data: Data([0]))
        hasher.update(data: body)
        return hasher.finalize().map { String(format: "%02x", $0) }.joined()
    }

    /// The pending key for `intent`, minting one when none is pending.
    func key(for intent: String, now: Date = Date()) -> String {
        lock.lock()
        defer { lock.unlock() }
        var entries = load()
        entries = entries.filter { now.timeIntervalSince($0.value.at) < maxAge }
        if let entry = entries[intent] { return entry.key }
        let key = UUID().uuidString
        entries[intent] = Entry(key: key, at: now)
        save(entries)
        return key
    }

    /// The server answered definitively; the next identical intent is new.
    func resolve(_ intent: String) {
        lock.lock()
        defer { lock.unlock() }
        var entries = load()
        guard entries.removeValue(forKey: intent) != nil else { return }
        save(entries)
    }

    /// Whether `intent` still awaits a definitive answer.
    func isPending(_ intent: String) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        return load()[intent] != nil
    }

    private func load() -> [String: Entry] {
        guard let data = defaults.data(forKey: defaultsKey),
              let entries = try? JSONDecoder().decode([String: Entry].self, from: data)
        else { return [:] }
        return entries
    }

    private func save(_ entries: [String: Entry]) {
        if entries.isEmpty {
            defaults.removeObject(forKey: defaultsKey)
        } else if let data = try? JSONEncoder().encode(entries) {
            defaults.set(data, forKey: defaultsKey)
        }
    }
}
