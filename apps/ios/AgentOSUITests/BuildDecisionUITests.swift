import XCTest

/// Run against `verify_work_browser.py --serve-only
/// --decision-answer-result failure-once`.
final class BuildDecisionUITests: XCTestCase {
    private let proofDirectory = URL(
        fileURLWithPath: "/tmp/agentos-build-decision-ui-proof",
        isDirectory: true)

    override func setUpWithError() throws {
        continueAfterFailure = false
        try FileManager.default.createDirectory(
            at: proofDirectory,
            withIntermediateDirectories: true)
    }

    @MainActor
    func testDisclosuresFailureRetryAndResultingBuildState() async throws {
        let app = launchApp()

        XCTAssertTrue(app.navigationBars["Build"].waitForExistence(timeout: 12))
        XCTAssertTrue(app.staticTexts["Needs you"].waitForExistence(timeout: 5))
        let review = app.buttons["Review decision"]
        XCTAssertTrue(review.waitForExistence(timeout: 5))
        review.tap()

        let reviewNavigation = app.navigationBars["Review decision"]
        XCTAssertTrue(reviewNavigation.waitForExistence(timeout: 5))
        XCTAssertTrue(app.staticTexts[
            "Approve this exact specification?"
        ].waitForExistence(timeout: 5))
        XCTAssertTrue(app.staticTexts[
            "This Build stays paused and no code runs."
        ].exists)
        XCTAssertTrue(app.staticTexts[
            "No option is selected automatically."
        ].exists)
        try capture("01-action-first")

        let exactSpecification = app.buttons.matching(
            NSPredicate(format: "label CONTAINS %@", "Exact specification")
        ).firstMatch
        XCTAssertTrue(exactSpecification.waitForExistence(timeout: 3))
        exactSpecification.tap()
        XCTAssertTrue(app.staticTexts.matching(
            NSPredicate(
                format: "label CONTAINS %@",
                "Deliver the complete digest-bound Build specification")
        ).firstMatch.waitForExistence(timeout: 3))
        try capture("02-exact-specification")
        exactSpecification.tap()

        let details = app.buttons["Decision details"]
        XCTAssertTrue(details.waitForExistence(timeout: 3))
        details.tap()
        XCTAssertTrue(app.staticTexts.matching(
            NSPredicate(
                format: "label CONTAINS %@",
                "Returns the specification for changes before any code runs")
        ).firstMatch.waitForExistence(timeout: 3))
        details.tap()

        let approve = app.buttons["Approve"]
        XCTAssertTrue(approve.waitForExistence(timeout: 3))
        approve.tap()

        let failure = app.staticTexts[
            "The decision couldn’t be recorded. Try again."
        ]
        XCTAssertTrue(failure.waitForExistence(timeout: 5))
        XCTAssertTrue(reviewNavigation.exists)
        XCTAssertTrue(approve.isEnabled)
        try capture("03-failure-preserves-decision")

        var proof = try await json(at: "/api/v1/proof-state")
        var requests = try decisionRequests(in: proof)
        XCTAssertEqual(requests.count, 1)
        XCTAssertEqual(requests[0]["agent"] as? Bool, true)
        XCTAssertEqual(requests[0]["attempt"] as? Int, 1)
        XCTAssertFalse((requests[0]["idempotency_key"] as? String ?? "").isEmpty)

        approve.tap()
        XCTAssertTrue(reviewNavigation.waitForNonExistence(timeout: 8))

        XCTAssertTrue(app.staticTexts[
            "Approval is recorded. Waiting to start."
        ].waitForExistence(timeout: 8))
        XCTAssertTrue(app.staticTexts["Building"].exists)
        XCTAssertFalse(app.buttons["Review decision"].exists)
        try capture("04-resulting-build-state")

        proof = try await json(at: "/api/v1/proof-state")
        requests = try decisionRequests(in: proof)
        XCTAssertEqual(requests.count, 2)
        XCTAssertEqual(requests[1]["attempt"] as? Int, 2)
        // A 503 leaves the outcome unknown: the retry must carry the same
        // Idempotency-Key so a server that did commit replays its answer
        // instead of recording the decision twice.
        XCTAssertEqual(requests[0]["idempotency_key"] as? String,
                       requests[1]["idempotency_key"] as? String,
                       "retry after an ambiguous failure must reuse the key")
        XCTAssertEqual(proof["approved"] as? Bool, true)

        let build = try await json(at: "/api/v1/builds/M-WORK-1")
        XCTAssertEqual(build["state"] as? String, "Building")
        XCTAssertNil(build["current_action"] as? [String: Any])
    }

    @MainActor
    func testQuotaWatchdogRequiresOneExplicitChoice() async throws {
        let app = launchApp()

        XCTAssertTrue(app.navigationBars["Build"].waitForExistence(timeout: 12))
        XCTAssertTrue(app.staticTexts["Needs you"].waitForExistence(timeout: 5))
        app.buttons["Review decision"].tap()

        XCTAssertTrue(app.navigationBars["Review decision"].waitForExistence(timeout: 5))
        XCTAssertTrue(app.staticTexts[
            "Make one merge attempt now?"
        ].waitForExistence(timeout: 5))
        XCTAssertTrue(app.staticTexts[
            "The Build remains paused; no GitHub action runs automatically."
        ].exists)
        XCTAssertTrue(app.buttons["Merge once"].exists)
        XCTAssertTrue(app.buttons["Keep open"].exists)
        XCTAssertTrue(app.staticTexts.matching(
            NSPredicate(format: "label CONTAINS %@", "exact reviewed head")
        ).firstMatch.exists)
        XCTAssertTrue(app.staticTexts.matching(
            NSPredicate(format: "label CONTAINS %@", "No GitHub action runs automatically")
        ).firstMatch.exists)
        try capture("05-quota-watchdog-choice")

        app.buttons["Keep open"].tap()
        XCTAssertTrue(app.navigationBars["Review decision"].waitForNonExistence(timeout: 8))
        XCTAssertTrue(app.staticTexts["Ready to review"].waitForExistence(timeout: 8))
        XCTAssertFalse(app.buttons["Review decision"].exists)

        let proof = try await json(at: "/api/v1/proof-state")
        let requests = try decisionRequests(in: proof)
        XCTAssertEqual(requests.count, 1)
        XCTAssertEqual(requests[0]["choice"] as? String, "defer")
        try capture("06-quota-watchdog-kept-paused")
    }

    @MainActor
    func testDecisionReviewAtAccessibilitySizeKeepsChoicesReachable() throws {
        let app = launchApp([
            "-UIPreferredContentSizeCategoryName",
            "UICTContentSizeCategoryAccessibilityXXL",
        ])

        XCTAssertTrue(app.navigationBars["Build"].waitForExistence(timeout: 12))
        let review = app.buttons["Review decision"]
        XCTAssertTrue(review.waitForExistence(timeout: 5))
        try capture("07-build-decision-prioritized")
        review.tap()

        let navigation = app.navigationBars["Review decision"]
        XCTAssertTrue(navigation.waitForExistence(timeout: 5))
        XCTAssertTrue(app.staticTexts[
            "Approve this exact specification?"
        ].waitForExistence(timeout: 5))
        XCTAssertTrue(app.staticTexts[
            "No option is selected automatically."
        ].exists)
        try capture("08-decision-accessibility-question")

        let approve = app.buttons["Approve"]
        scrollTo(approve, in: app)
        XCTAssertTrue(app.buttons["Request changes"].exists)
        XCTAssertTrue(app.buttons["Discard Build"].exists)
        XCTAssertTrue(app.staticTexts.matching(NSPredicate(
            format: "label CONTAINS %@", "Authorizes this exact digest-bound Build"
        )).firstMatch.exists)
        try capture("09-decision-accessibility-actions")

        let exactSpecification = app.buttons.matching(
            NSPredicate(format: "label CONTAINS %@", "Exact specification")
        ).firstMatch
        scrollTo(exactSpecification, in: app)
        exactSpecification.tap()
        let outcome = app.staticTexts.matching(NSPredicate(
            format: "label CONTAINS %@",
            "Deliver the complete digest-bound Build specification"
        )).firstMatch
        XCTAssertTrue(outcome.waitForExistence(timeout: 3))
        scrollTo(outcome, in: app)

        navigation.buttons["Done"].tap()
        XCTAssertTrue(navigation.waitForNonExistence(timeout: 5))
        XCTAssertTrue(app.navigationBars["Build"].waitForExistence(timeout: 5))
        XCTAssertTrue(app.buttons["Review decision"].exists)
    }

    @MainActor
    private func launchApp(_ additionalArguments: [String] = []) -> XCUIApplication {
        let app = XCUIApplication()
        app.launchArguments = [
            "-agentos-token", "proof-token",
            "-agentos.baseURL", "http://127.0.0.1:8767",
            "-agentos-tab", "builds",
            "-agentos-build", "M-WORK-1",
        ] + additionalArguments
        app.launch()
        return app
    }

    @MainActor
    private func scrollTo(_ element: XCUIElement, in app: XCUIApplication) {
        for _ in 0..<10 where !element.isHittable {
            app.swipeUp()
        }
        XCTAssertTrue(element.waitForExistence(timeout: 3))
        XCTAssertTrue(element.isHittable)
    }

    private func decisionRequests(
        in proof: [String: Any]
    ) throws -> [[String: Any]] {
        try XCTUnwrap(proof["requests"] as? [[String: Any]])
            .filter { $0["operation"] as? String == "answer_decision" }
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
