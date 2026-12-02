import XCTest

/// Run against `verify_work_browser.py --serve-only`.
///
/// Exercises agentos://decision/<id> arrivals on BuildsView:
/// cold init → route, warm dismiss-sheets → route, foreground preserve,
/// and stale-target empty state. Screenshots are simulator evidence only.
final class DecisionDeepLinkUITests: XCTestCase {
    private let proofDirectory = URL(
        fileURLWithPath: "/tmp/agentos-decision-deep-link-ui-proof",
        isDirectory: true)

    private let primaryDecisionID = "D-PROOF-APPROVAL"
    private let primaryQuestion = "Approve this exact specification?"
    private let secondaryDecisionID = "D-PROOF-SECONDARY"
    private let secondaryQuestion = "Approve the secondary Build boundary?"
    private let staleDecisionID = "D-STALE-NOT-OPEN"

    override func setUpWithError() throws {
        continueAfterFailure = false
        try FileManager.default.createDirectory(
            at: proofDirectory,
            withIntermediateDirectories: true)
    }

    @MainActor
    func testColdLaunchRoutesToOwningBuildDecisionSheet() async throws {
        let app = launchApp(link: "agentos://decision/\(primaryDecisionID)")

        try await assertOpenDecision(
            id: primaryDecisionID, missionID: "M-WORK-1")
        try assertReviewSheet(
            in: app,
            question: primaryQuestion,
            captureName: "01-cold-route-decision")
        XCTAssertFalse(app.navigationBars["Operations"].exists)
        XCTAssertFalse(app.navigationBars["Work"].exists)
    }

    @MainActor
    func testWarmArrivalDismissesSheetAndRoutesToSecondaryBuild() async throws {
        // Warm start: open the default Build with its review sheet already up.
        let app = launchApp(additionalArguments: [
            "-agentos-build", "M-WORK-1",
            "-agentos-review-decision", primaryDecisionID,
        ])

        try assertReviewSheet(
            in: app,
            question: primaryQuestion,
            captureName: "02-warm-before-reroute")

        // Arrive on a different decision / Build while the first sheet is open.
        app.open(try XCTUnwrap(URL(
            string: "agentos://decision/\(secondaryDecisionID)")))

        try await assertOpenDecision(
            id: secondaryDecisionID, missionID: "M-BUILD-SECONDARY")
        try assertReviewSheet(
            in: app,
            question: secondaryQuestion,
            captureName: "03-warm-route-secondary")
        XCTAssertFalse(app.staticTexts[primaryQuestion].exists)
        XCTAssertFalse(app.navigationBars["Operations"].exists)
    }

    @MainActor
    func testForegroundWithoutArrivalPreservesNavigationStack() throws {
        let app = launchApp(additionalArguments: [
            "-agentos-build", "M-WORK-1",
            "-agentos-review-decision", primaryDecisionID,
        ])

        try assertReviewSheet(
            in: app,
            question: primaryQuestion,
            captureName: "04-foreground-before")

        XCUIDevice.shared.press(.home)
        // Give SpringBoard a beat; no new agentos:// arrival is delivered.
        Thread.sleep(forTimeInterval: 1.0)
        app.activate()

        // No new arrival: same Build + review sheet must remain.
        try assertReviewSheet(
            in: app,
            question: primaryQuestion,
            captureName: "05-foreground-preserved")
        XCTAssertFalse(app.navigationBars["Operations"].exists)
    }

    @MainActor
    func testStaleDecisionShowsNoLongerAvailableEmptyState() async throws {
        let proof = try await json(at: "/api/v1/proof-state")
        let openIDs = try XCTUnwrap(proof["open_decision_ids"] as? [String])
        XCTAssertFalse(openIDs.contains(staleDecisionID))
        XCTAssertEqual(proof["stale_decision_id"] as? String, staleDecisionID)

        let app = launchApp(link: "agentos://decision/\(staleDecisionID)")

        let review = app.navigationBars["Review decision"]
        XCTAssertTrue(review.waitForExistence(timeout: 12))
        XCTAssertTrue(app.staticTexts[
            "Decision no longer available"
        ].waitForExistence(timeout: 5))
        XCTAssertTrue(app.staticTexts[
            "It may already have been answered."
        ].exists)
        XCTAssertFalse(app.staticTexts[primaryQuestion].exists)
        XCTAssertFalse(app.navigationBars["Operations"].exists)
        try capture("06-stale-decision-empty")
    }

    // MARK: - Helpers

    @MainActor
    private func launchApp(
        link: String? = nil,
        additionalArguments: [String] = []
    ) -> XCUIApplication {
        let app = XCUIApplication()
        app.launchArguments = [
            "-agentos-token", "proof-token",
            "-agentos.baseURL", "http://127.0.0.1:8767",
            "-agentos-tab", "builds",
        ] + additionalArguments
        if let link {
            app.launchArguments += ["-agentos-link", link]
        }
        app.launch()
        return app
    }

    @MainActor
    private func assertReviewSheet(
        in app: XCUIApplication,
        question: String,
        captureName: String
    ) throws {
        let review = app.navigationBars["Review decision"]
        XCTAssertTrue(review.waitForExistence(timeout: 12))
        XCTAssertTrue(app.staticTexts[question].waitForExistence(timeout: 5))
        // Real DecisionCardView content — not the legacy Operations Work sheet.
        XCTAssertTrue(
            app.buttons["Approve"].exists
                || app.buttons["Request changes"].exists
                || app.staticTexts["Decision no longer available"].exists)
        try capture(captureName)
    }

    private func assertOpenDecision(
        id: String, missionID: String
    ) async throws {
        let proof = try await json(at: "/api/v1/proof-state")
        let openIDs = try XCTUnwrap(proof["open_decision_ids"] as? [String])
        XCTAssertTrue(openIDs.contains(id))
        let missionIDs = try XCTUnwrap(
            proof["open_decision_mission_ids"] as? [String: String])
        XCTAssertEqual(missionIDs[id], missionID)
    }

    private func json(at path: String) async throws -> [String: Any] {
        let url = try XCTUnwrap(URL(
            string: "http://127.0.0.1:8767\(path)"))
        let (data, response) = try await URLSession.shared.data(from: url)
        XCTAssertEqual((response as? HTTPURLResponse)?.statusCode, 200)
        return try XCTUnwrap(
            JSONSerialization.jsonObject(with: data) as? [String: Any])
    }

    @MainActor
    private func capture(_ name: String) throws {
        let screenshot = XCUIScreen.main.screenshot()
        let attachment = XCTAttachment(screenshot: screenshot)
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
        try screenshot.pngRepresentation.write(
            to: proofDirectory.appendingPathComponent("\(name).png"),
            options: .atomic)
    }
}
