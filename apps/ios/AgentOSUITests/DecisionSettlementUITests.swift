import Network
import XCTest

/// Answer races on the iPhone, served from inside this test runner by
/// `AnswerRaceFixture` on 127.0.0.1 — no external fixture server.
///
/// The fixture lists one open Decision, has no packet for it, and refuses
/// its answer with the Agent API's `409 decision.already_answered`, carrying
/// the settlement of the answer that won. The card must replace the generic
/// already-handled line with that settlement, and a field the settlement
/// lacks reads "unavailable" — never as a delivery that happened.
final class DecisionSettlementUITests: XCTestCase {
    override func setUpWithError() throws {
        continueAfterFailure = false
    }

    @MainActor
    func testLostAnswerShowsTheCompleteSettlement() throws {
        let decisionID = "D-RACE-SETTLED"
        let answeredAt = "2026-11-14T14:05:00Z"
        let fixture = try serve(port: 8771, decisionID: decisionID, settlement: """
            {"answerer": "alice", "channel": "web", "answered_at": "\(answeredAt)",
             "delivery_state": "delivered"}
            """)
        let app = launchApp(port: 8771, decisionID: decisionID)
        answer(in: app)

        for line in [
            "Already answered elsewhere.",
            "Answered by: Alice",
            "Channel: web",
            "Answered at: \(localDateTime(answeredAt))",
            "Delivery state: delivered",
        ] {
            XCTAssertTrue(text(in: app, containing: line).waitForExistence(timeout: 5), line)
        }
        XCTAssertFalse(text(in: app, containing: ": unavailable").exists)
        XCTAssertFalse(text(in: app, containing: "already handled elsewhere").exists)
        XCTAssertEqual(fixture.answers, [decisionID])
        capture("decision-settlement-complete")
    }

    @MainActor
    func testLostAnswerWithMissingSettlementFieldsSaysUnavailable() throws {
        let decisionID = "D-RACE-PARTIAL"
        let fixture = try serve(port: 8772, decisionID: decisionID, settlement: """
            {"channel": "ios", "answered_at": null, "delivery_state": null}
            """)
        let app = launchApp(port: 8772, decisionID: decisionID)
        answer(in: app)

        for line in [
            "Already answered elsewhere.",
            "Answered by: unavailable",
            "Channel: ios",
            "Answered at: unavailable",
            "Delivery state: unavailable",
        ] {
            XCTAssertTrue(text(in: app, containing: line).waitForExistence(timeout: 5), line)
        }
        XCTAssertFalse(text(in: app, containing: "Delivery state: delivered").exists)
        XCTAssertFalse(text(in: app, containing: "already handled elsewhere").exists)
        XCTAssertEqual(fixture.answers, [decisionID])
        capture("decision-settlement-missing-fields")
    }

    // MARK: - Helpers

    private func serve(
        port: UInt16, decisionID: String, settlement: String
    ) throws -> AnswerRaceFixture {
        let fixture = try AnswerRaceFixture(
            port: port, decisionID: decisionID, settlement: settlement)
        XCTAssertTrue(fixture.start(), "the answer-race fixture must listen on \(port)")
        addTeardownBlock { fixture.stop() }
        return fixture
    }

    @MainActor
    private func launchApp(port: UInt16, decisionID: String) -> XCUIApplication {
        let app = XCUIApplication()
        app.launchArguments = ["-agentos-token", "proof-token",
                               "-agentos.baseURL", "http://127.0.0.1:\(port)",
                               "-agentos-tab", "builds",
                               "-agentos-link", "agentos://decision/\(decisionID)"]
        app.launch()
        return app
    }

    @MainActor
    private func answer(in app: XCUIApplication) {
        XCTAssertTrue(app.navigationBars["Review decision"].waitForExistence(timeout: 12))
        let approve = app.buttons["Approve"]
        XCTAssertTrue(approve.waitForExistence(timeout: 5))
        approve.tap()
    }

    @MainActor
    private func text(in app: XCUIApplication, containing value: String) -> XCUIElement {
        app.staticTexts.matching(NSPredicate(format: "label CONTAINS %@", value)).firstMatch
    }

    /// The card shows the answer time in the device's locale and time zone,
    /// which the simulator shares with this runner.
    private func localDateTime(_ raw: String) -> String {
        let parser = ISO8601DateFormatter()
        parser.formatOptions = [.withInternetDateTime]
        guard let date = parser.date(from: raw) else { return raw }
        let formatter = DateFormatter()
        formatter.locale = .current
        formatter.calendar = .current
        formatter.timeZone = .current
        formatter.dateStyle = .medium
        formatter.timeStyle = .short
        return formatter.string(from: date)
    }

    @MainActor
    private func capture(_ name: String) {
        let attachment = XCTAttachment(screenshot: XCUIScreen.main.screenshot())
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }
}

/// A loopback HTTP/1.1 fixture for one answer race: one request per
/// connection, then `Connection: close`. The Decision stays listed on every
/// read, so the card the race left behind is still there to show the result.
private final class AnswerRaceFixture: @unchecked Sendable {
    private let decisionID: String
    private let decisions: Data
    private let refusal: Data
    private let listener: NWListener
    private let queue = DispatchQueue(label: "agentos.answer-race-fixture")
    private let lock = NSLock()
    private var answered: [String] = []

    /// Decision ids whose answer the fixture refused, in order.
    var answers: [String] { lock.withLock { answered } }

    init(port: UInt16, decisionID: String, settlement: String) throws {
        self.decisionID = decisionID
        decisions = Data("""
            [{"decision_id": "\(decisionID)", "title": "Approve the answer-race Build",
              "question": "Approve the answer-race Build?", "options": ["approve"],
              "created_at": "2026-11-14T14:00:00Z"}]
            """.utf8)
        refusal = Data("""
            {"error": "service_conflict", "detail": "\(decisionID)",
             "service_code": "decision.already_answered", "settlement": \(settlement)}
            """.utf8)
        let parameters = NWParameters.tcp
        parameters.allowLocalEndpointReuse = true
        parameters.requiredInterfaceType = .loopback
        listener = try NWListener(
            using: parameters, on: try XCTUnwrap(NWEndpoint.Port(rawValue: port)))
    }

    func start() -> Bool {
        let settled = DispatchSemaphore(value: 0)
        listener.stateUpdateHandler = { state in
            switch state {
            case .ready, .failed, .cancelled: settled.signal()
            default: break
            }
        }
        listener.newConnectionHandler = { [self] connection in
            connection.start(queue: queue)
            receive(on: connection, buffer: Data())
        }
        listener.start(queue: queue)
        _ = settled.wait(timeout: .now() + 5)
        return listener.state == .ready
    }

    func stop() {
        listener.cancel()
    }

    private func receive(on connection: NWConnection, buffer: Data) {
        connection.receive(minimumIncompleteLength: 1, maximumLength: 65_536) {
            [self] data, _, complete, error in
            var buffer = buffer
            if let data { buffer.append(data) }
            if let request = FixtureRequest(buffer) {
                respond(to: request, on: connection)
            } else if complete || error != nil {
                connection.cancel()
            } else {
                receive(on: connection, buffer: buffer)
            }
        }
    }

    private func respond(to request: FixtureRequest, on connection: NWConnection) {
        let (status, body) = route(request)
        let reason = [200: "OK", 404: "Not Found", 409: "Conflict"][status] ?? "Status"
        var response = Data((
            "HTTP/1.1 \(status) \(reason)\r\n"
            + "Content-Type: application/json\r\n"
            + "Content-Length: \(body.count)\r\n"
            + "Connection: close\r\n\r\n").utf8)
        response.append(body)
        connection.send(content: response, completion: .contentProcessed { _ in
            connection.cancel()
        })
    }

    private func route(_ request: FixtureRequest) -> (Int, Data) {
        let decisionsPath = "/api/agent/v1/decisions"
        switch (request.method, request.path) {
        case ("GET", decisionsPath):
            return (200, decisions)
        case ("POST", "\(decisionsPath)/\(decisionID)/answer"):
            lock.withLock { answered.append(decisionID) }
            return (409, refusal)
        default:
            return (404, Data(#"{"error": "not_found"}"#.utf8))
        }
    }
}

/// The request line of one HTTP/1.1 request, once its head and its
/// `Content-Length` body have both arrived.
private struct FixtureRequest {
    var method: String
    var path: String

    init?(_ buffer: Data) {
        guard let end = buffer.range(of: Data("\r\n\r\n".utf8)) else { return nil }
        let head = String(decoding: buffer[buffer.startIndex..<end.lowerBound], as: UTF8.self)
        let lines = head.components(separatedBy: "\r\n")
        let parts = lines.first?.split(separator: " ") ?? []
        let length = lines.dropFirst().compactMap { line -> Int? in
            let pair = line.split(separator: ":", maxSplits: 1)
            guard pair.count == 2, pair[0].lowercased() == "content-length" else { return nil }
            return Int(pair[1].trimmingCharacters(in: .whitespaces))
        }.first ?? 0
        guard parts.count >= 2, buffer.distance(
            from: end.upperBound, to: buffer.endIndex) >= length else { return nil }
        method = String(parts[0])
        path = String(parts[1].split(separator: "?").first ?? "")
    }
}
