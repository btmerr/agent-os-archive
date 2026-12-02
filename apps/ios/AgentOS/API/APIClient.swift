import Foundation

/// The recorded answer a `decision.already_answered` refusal carries as
/// `settlement`: who answered, on which channel, when, and whether that
/// answer was delivered. Every field is optional and decodes lossily, so a
/// partial settlement never hides the fields that did arrive.
nonisolated struct DecisionSettlement: Decodable, Equatable, Sendable {
    var answerer: String?
    var channel: String?
    var answeredAt: String?
    var deliveryState: String?

    init(answerer: String? = nil, channel: String? = nil,
         answeredAt: String? = nil, deliveryState: String? = nil) {
        self.answerer = answerer
        self.channel = channel
        self.answeredAt = answeredAt
        self.deliveryState = deliveryState
    }

    private enum CodingKeys: String, CodingKey {
        case answerer, channel, answeredAt, deliveryState
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        func text(_ key: CodingKeys) -> String? {
            guard let value = try? container.decodeIfPresent(String.self, forKey: key)
            else { return nil }
            let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
            return trimmed.isEmpty ? nil : trimmed
        }
        answerer = text(.answerer)
        channel = text(.channel)
        answeredAt = text(.answeredAt)
        deliveryState = text(.deliveryState)
    }
}

/// Agent-API error envelope: {"error", "detail", "service_code"}, plus the
/// `settlement` a `decision.already_answered` refusal may carry.
nonisolated struct APIError: Error, Equatable, Sendable {
    var httpStatus: Int
    var code: String?
    var serviceCode: String?
    var detail: String?
    var settlement: DecisionSettlement? = nil

    /// Route-level 404 (older deployed server without a twin) vs a
    /// service 404 like mission.not_found, which carries a service_code.
    var isMissingRoute: Bool { httpStatus == 404 && serviceCode == nil }

    var message: String {
        if let detail, !detail.isEmpty { return detail }
        if let serviceCode, !serviceCode.isEmpty { return serviceCode }
        if let code, !code.isEmpty { return code }
        switch httpStatus {
        case 0:
            return "Agent OS couldn’t be reached. Check the server address and your network."
        case 401:
            return "The agent token wasn’t accepted. Check Settings, then try again."
        case 403:
            return "This device doesn’t have access to that action."
        case 404:
            return "This feature isn’t available. Update the Agent OS server, then try again."
        case 429:
            return "Agent OS is busy right now. Wait a moment, then try again."
        case 500...599:
            return "Agent OS couldn’t complete this request. Try again in a moment."
        default:
            return "Agent OS couldn’t complete this request. Try again."
        }
    }
}

/// Bearer-token client for the agent and Product API namespaces — raw JSON,
/// no cookies, no CSRF. Agent routes remain the default; callers select the
/// Product namespace explicitly for consumer reads and Product actions.
nonisolated struct APIClient: Sendable {
    enum Namespace: Sendable {
        case agent
        case product

        fileprivate var prefix: String {
            switch self {
            case .agent: "/api/agent/v1/"
            case .product: "/api/v1/"
            }
        }
    }

    let baseURL: URL
    let token: String

    private let session: URLSession
    private let longPollSession: URLSession
    private let mutationKeys: PendingMutationKeys

    init(
        baseURL: URL, token: String,
        session: URLSession? = nil, longPollSession: URLSession? = nil,
        mutationKeys: PendingMutationKeys = .shared
    ) {
        self.baseURL = baseURL
        self.token = token
        self.mutationKeys = mutationKeys
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 30
        config.waitsForConnectivity = false
        self.session = session ?? URLSession(configuration: config)
        // The server holds /events up to ~25s before answering.
        let longPoll = URLSessionConfiguration.ephemeral
        longPoll.timeoutIntervalForRequest = 45
        longPoll.waitsForConnectivity = false
        self.longPollSession = longPollSession ?? URLSession(configuration: longPoll)
    }

    static func decoder() -> JSONDecoder {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return decoder
    }

    /// Sorted keys: the same intent must encode to the same bytes every
    /// time, because those bytes identify the pending `Idempotency-Key`.
    static func encoder() -> JSONEncoder {
        let encoder = JSONEncoder()
        encoder.keyEncodingStrategy = .convertToSnakeCase
        encoder.outputFormatting = [.sortedKeys]
        return encoder
    }

    // MARK: Requests

    private func url(_ path: String, namespace: Namespace = .agent,
                     query: [String: String] = [:]) -> URL {
        var components = URLComponents(
            url: baseURL, resolvingAgainstBaseURL: false) ?? URLComponents()
        components.path = namespace.prefix + path
        if !query.isEmpty {
            components.queryItems = query.map { URLQueryItem(name: $0.key, value: $0.value) }
        }
        return components.url(relativeTo: baseURL) ?? baseURL
    }

    private func run(_ request: URLRequest, longPoll: Bool = false) async throws -> Data {
        var request = request
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        let (data, response): (Data, URLResponse)
        do {
            (data, response) = try await (longPoll ? longPollSession : session)
                .data(for: request)
        } catch let error as URLError {
            throw APIError(httpStatus: 0, code: "transport",
                           serviceCode: nil, detail: describe(error))
        }
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        guard (200..<300).contains(status) else {
            struct ErrorBody: Decodable {
                var error: String
                var detail: String?
                var serviceCode: String?
                var settlement: DecisionSettlement?

                private enum CodingKeys: String, CodingKey {
                    case error, detail, serviceCode, settlement
                }

                /// A malformed settlement drops only the settlement, never
                /// the typed error it rides on.
                init(from decoder: Decoder) throws {
                    let container = try decoder.container(keyedBy: CodingKeys.self)
                    error = try container.decode(String.self, forKey: .error)
                    detail = try container.decodeIfPresent(String.self, forKey: .detail)
                    serviceCode = try container.decodeIfPresent(
                        String.self, forKey: .serviceCode)
                    settlement = try? container.decodeIfPresent(
                        DecisionSettlement.self, forKey: .settlement)
                }
            }
            guard let body = try? Self.decoder().decode(ErrorBody.self, from: data)
            else {
                throw APIError(
                    httpStatus: status, code: "invalid_error_envelope",
                    serviceCode: nil,
                    detail: "Agent OS returned an invalid error response.")
            }
            throw APIError(httpStatus: status, code: body.error,
                           serviceCode: body.serviceCode, detail: body.detail,
                           settlement: body.settlement)
        }
        return data
    }

    private func describe(_ error: URLError) -> String {
        switch error.code {
        case .timedOut:
            "Agent OS took too long to respond. Try again."
        case .cannotFindHost, .cannotConnectToHost, .notConnectedToInternet,
             .networkConnectionLost, .dnsLookupFailed:
            "Agent OS couldn’t be reached. Check the server address and your network."
        case .secureConnectionFailed, .serverCertificateUntrusted:
            "A secure connection to Agent OS couldn’t be made. Check the server certificate."
        default:
            "Connection failed. Try again."
        }
    }

    private func decode<T: Decodable>(_ data: Data) throws -> T {
        do {
            return try Self.decoder().decode(T.self, from: data)
        } catch {
            throw APIError(httpStatus: 200, code: "decode_error",
                           serviceCode: nil, detail:
                            "Agent OS returned data this version of the app couldn’t read.")
        }
    }

    // MARK: Public surface

    func get<T: Decodable>(
        _ path: String, namespace: Namespace = .agent,
        query: [String: String] = [:]
    ) async throws -> T {
        let data = try await run(URLRequest(
            url: url(path, namespace: namespace, query: query)))
        return try decode(data)
    }

    /// List endpoints decode lossily: one malformed node never blanks a tab.
    func getList<T: Decodable & Sendable>(_ path: String) async throws -> [T] {
        let wrapper: LossyArray<T> = try await get(path)
        return wrapper.elements
    }

    /// A caller that omits `idempotencyKey` gets one per intent (route +
    /// body) that outlives a lost response: a retry of the same intent
    /// replays the server's original answer instead of committing twice.
    /// The key is released on any definitive answer (2xx or 4xx) and kept
    /// on transport failure or 5xx, where the outcome is unknown.
    func post<T: Decodable, Body: Encodable>(
        _ path: String, body: Body, idempotencyKey: String? = nil,
        agent: Bool = true
    ) async throws -> T {
        let namespace: Namespace = agent ? .agent : .product
        var request = URLRequest(url: url(path, namespace: namespace))
        request.httpMethod = "POST"
        let encoded = try Self.encoder().encode(body)
        request.httpBody = encoded
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        let intent = idempotencyKey == nil
            ? PendingMutationKeys.intent(route: namespace.prefix + path, body: encoded)
            : nil
        let key = idempotencyKey ?? mutationKeys.key(for: intent ?? "")
        request.setValue(key, forHTTPHeaderField: "Idempotency-Key")
        do {
            let data = try await run(request)
            if let intent { mutationKeys.resolve(intent) }
            return try decode(data)
        } catch let error as APIError {
            if let intent, (400..<500).contains(error.httpStatus) {
                mutationKeys.resolve(intent)
            }
            throw error
        }
    }

    func longPollEvents(since cursor: String) async throws -> EventPage {
        let request = URLRequest(url: url("events", query: ["since": cursor]))
        let data = try await run(request, longPoll: true)
        return try decode(data)
    }

    /// Humanized run log: documented agent twin first; on a route-level
    /// 404 (older deployed server) the cockpit GET (identity-only, no
    /// CSRF on GET); nil → caller falls back to raw events[].
    func missionStream(missionID: String) async -> [String]? {
        do {
            let lines: LossyArray<String> = try await get("missions/\(missionID)/stream")
            return lines.elements
        } catch let error as APIError where error.isMissingRoute {
            if let data = try? await run(
                URLRequest(url: url(
                    "missions/\(missionID)/stream", namespace: .product))
            ), let lines: LossyArray<String> = try? decode(data) {
                return lines.elements
            }
            return nil
        } catch {
            return nil
        }
    }
}

/// {} for bodyless POSTs (run/cancel/retry).
nonisolated struct EmptyBody: Encodable {}
