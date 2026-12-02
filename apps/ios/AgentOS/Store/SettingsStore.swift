import Foundation
import Observation

/// Server URL (UserDefaults) + agent token (Keychain). The token is the
/// shared bearer from ~/.local/state/agent-os-v1/agent-token on the Mac,
/// pasted once via Universal Clipboard.
@Observable
final class SettingsStore {
    static let defaultBaseURL = "https://agentos-core.example.ts.net"
    private static let baseURLKey = "agentos.baseURL"

    var baseURLString: String {
        didSet {
            UserDefaults.standard.set(baseURLString, forKey: Self.baseURLKey)
        }
    }
    private(set) var token: String

    enum Connection: Equatable {
        case unknown
        case testing
        case ok(String)
        case failed(String)
    }
    var connection: Connection = .unknown

    enum PushRegistrationStatus: Equatable {
        case idle
        case registering
        case ready
        case failed(String)
    }
    var pushRegistrationStatus: PushRegistrationStatus = .idle

    init() {
        baseURLString = UserDefaults.standard.string(forKey: Self.baseURLKey)
            ?? Self.defaultBaseURL
        var stored = Keychain.readToken() ?? ""
        #if DEBUG
        // Simulator proof rig only: `simctl launch … -agentos-token X`
        // lands in the volatile argument domain; never persisted.
        if stored.isEmpty,
           let injected = UserDefaults.standard.string(forKey: "agentos-token") {
            stored = injected
        }
        #endif
        token = stored
    }

    var isConfigured: Bool { !token.isEmpty && baseURL != nil }

    var baseURL: URL? {
        validatedBaseURL(baseURLString)
    }

    private func validatedBaseURL(_ value: String) -> URL? {
        let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, let url = URL(string: trimmed),
              url.scheme != nil else { return nil }
        return url
    }

    func setToken(_ value: String) {
        let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
        token = trimmed
        if trimmed.isEmpty {
            Keychain.deleteToken()
        } else {
            Keychain.writeToken(trimmed)
        }
    }

    func makeClient() -> APIClient? {
        guard let url = baseURL, !token.isEmpty else { return nil }
        return APIClient(baseURL: url, token: token)
    }

    /// Doctor round-trip with per-failure-mode human hints.
    func testConnection(
        baseURLString candidateBaseURL: String? = nil,
        token candidateToken: String? = nil
    ) async {
        let token = (candidateToken ?? self.token)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let baseURL = validatedBaseURL(candidateBaseURL ?? self.baseURLString)
        guard !token.isEmpty, let baseURL else {
            connection = .failed(
                token.isEmpty
                    ? "Enter an agent token."
                    : "Enter a valid server URL.")
            return
        }
        let client = APIClient(baseURL: baseURL, token: token)
        connection = .testing
        do {
            let doctor: JSONValue = try await client.get("doctor")
            let version = doctor["version"]?.display ?? "?"
            connection = .ok("Connected to Agent OS · v\(version)")
        } catch let error as APIError {
            connection = .failed(hint(for: error))
        } catch {
            connection = .failed(String(describing: error))
        }
    }

    private func hint(for error: APIError) -> String {
        switch error.httpStatus {
        case 0:
            return error.detail
                ?? "Agent OS couldn’t be reached. Check the server address and your network."
        case 401:
            return "The agent token wasn’t accepted. Copy a new token from the Mac, then try again."
        case 403:
            return "This device doesn’t have access. Check Tailscale on this device, then try again."
        case 404 where error.isMissingRoute:
            return "Connection check isn’t available. Update the Agent OS server, then try again."
        case 503:
            return "Agent OS isn’t configured with an agent token yet."
        default:
            return error.detail ?? "Connection couldn’t be tested. Try again."
        }
    }
}
