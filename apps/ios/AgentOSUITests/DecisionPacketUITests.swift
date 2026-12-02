import XCTest

/// Run with `python -B -m tests.decision_packet_fixture` on localhost:8767.
///
/// The fixture serves apps/ios/AgentOSContractTests/Fixtures/
/// decision_packet_valid.json for D-PROOF-APPROVAL and a 404 for every other
/// decision. Every packet row is asserted before any answer is tapped.
final class DecisionPacketUITests: XCTestCase {
    private let decisionID = "D-PROOF-APPROVAL"
    private let unavailableDecisionID = "D-PROOF-SECONDARY"

    override func setUpWithError() throws {
        continueAfterFailure = false
    }

    @MainActor
    func testPacketRowsShowBeforeTheAnswerButtons() async throws {
        let packet = try await json(at: "/api/agent/v1/decisions/\(decisionID)/packet")
        let expiry = try XCTUnwrap(packet["expiry"] as? [String: Any])
        let expiresAt = try XCTUnwrap(expiry["expires_at"] as? String)
        XCTAssertEqual(expiresAt, "2026-12-31T18:00:00Z")
        XCTAssertEqual(expiry["answerable"] as? Bool, true)
        let rule = try XCTUnwrap(packet["rule"] as? [String: Any])
        XCTAssertEqual(rule["lane"] as? String, "guarded")
        XCTAssertEqual(rule["guarded_paths_matched"] as? [String], ["agentos/deploy.py"])
        let flags = try XCTUnwrap(packet["risk_flags"] as? [[String: Any]])
        XCTAssertEqual(flags.count, 1)
        XCTAssertEqual(flags.first?["flag"] as? String, "credential_path")
        let why = try XCTUnwrap(flags.first?["why"] as? String)
        XCTAssertEqual(why, "a credential-shaped file is writable")
        let evidence = try XCTUnwrap(packet["evidence"] as? [String: Any])
        let readiness = try XCTUnwrap(evidence["spec_readiness"] as? [String: Any])
        XCTAssertEqual(readiness["ready"] as? Bool, true)

        let app = launchApp(link: "agentos://decision/\(decisionID)")
        XCTAssertTrue(app.navigationBars["Review decision"].waitForExistence(timeout: 12))
        let approve = app.buttons["Approve"]
        XCTAssertTrue(approve.waitForExistence(timeout: 5))

        let rows = [
            text(in: app, containing: "\(localDateTime(expiresAt)) · can still be answered"),
            text(in: app, containing: "Guarded lane · matches agentos/deploy.py"),
            text(in: app, containing: "Credential path · deploy/signing.pem"),
            text(in: app, containing: why),
            text(in: app, containing: "Spec readiness: Ready · 2 checks · 0 blocking"),
        ]
        for row in rows {
            XCTAssertTrue(row.waitForExistence(timeout: 5), row.debugDescription)
            XCTAssertLessThan(row.frame.minY, approve.frame.minY, row.debugDescription)
        }
        XCTAssertFalse(app.staticTexts["Packet unavailable"].exists)
        capture("decision-packet-before-answer")
    }

    @MainActor
    func testFailedPacketReadSaysPacketUnavailable() async throws {
        let app = launchApp(link: "agentos://decision/\(unavailableDecisionID)")
        XCTAssertTrue(app.navigationBars["Review decision"].waitForExistence(timeout: 12))
        let unavailable = app.staticTexts["Packet unavailable"]
        XCTAssertTrue(unavailable.waitForExistence(timeout: 5))
        XCTAssertFalse(text(in: app, containing: "Spec readiness:").exists)
        capture("decision-packet-unavailable")
    }

    // MARK: - Helpers

    @MainActor
    private func launchApp(link: String) -> XCUIApplication {
        let app = XCUIApplication()
        app.launchArguments = ["-agentos-token", "proof-token", "-agentos.baseURL", "http://127.0.0.1:8767",
                               "-agentos-tab", "builds", "-agentos-link", link]
        app.launch()
        return app
    }

    @MainActor
    private func text(in app: XCUIApplication, containing value: String) -> XCUIElement {
        app.staticTexts.matching(NSPredicate(format: "label CONTAINS %@", value)).firstMatch
    }

    /// The card shows expiry in the device's locale and time zone, which
    /// the simulator shares with this runner.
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

    private func json(at path: String) async throws -> [String: Any] {
        let url = try XCTUnwrap(URL(string: "http://127.0.0.1:8767\(path)"))
        let (data, response) = try await URLSession.shared.data(from: url)
        XCTAssertEqual((response as? HTTPURLResponse)?.statusCode, 200)
        return try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
    }

    @MainActor
    private func capture(_ name: String) {
        let attachment = XCTAttachment(screenshot: XCUIScreen.main.screenshot())
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }
}
