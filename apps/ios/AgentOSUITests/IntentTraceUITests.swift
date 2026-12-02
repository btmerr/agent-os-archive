import XCTest

/// Run with `python -B -m tests.intent_trace_fixture` on localhost:8767.
final class IntentTraceUITests: XCTestCase {
    @MainActor
    func testProofRequirementsBeforeApproval() async throws {
        var reset = URLRequest(url: URL(string: "http://127.0.0.1:8767/api/v1/intent-fixture/reset")!)
        reset.httpMethod = "POST"
        _ = try await URLSession.shared.data(for: reset)
        let app = XCUIApplication()
        app.launchArguments = ["-agentos-token", "proof-token", "-agentos.baseURL", "http://127.0.0.1:8767",
                               "-agentos-tab", "builds", "-agentos-build", "M-WORK-1"]
        app.launch()
        let review = app.buttons["Review decision"]
        XCTAssertTrue(review.waitForExistence(timeout: 15))
        review.tap()
        let specification = app.buttons.matching(NSPredicate(format: "label CONTAINS %@", "Exact specification")).firstMatch
        XCTAssertTrue(specification.waitForExistence(timeout: 5))
        specification.tap()
        let requirement = app.staticTexts.matching(NSPredicate(format: "label CONTAINS %@",
            "An independent reviewer must name this criterion")).firstMatch
        for _ in 0..<5 where !requirement.isHittable { app.swipeUp() }
        XCTAssertTrue(requirement.isHittable)
        try capture("intent-proof-before-approval")
    }

    @MainActor
    func testBrowserProofRequirementDuringExecution() async throws {
        var reset = URLRequest(url: URL(string: "http://127.0.0.1:8767/api/v1/intent-fixture/browser")!)
        reset.httpMethod = "POST"
        _ = try await URLSession.shared.data(for: reset)
        let app = XCUIApplication()
        app.launchArguments = ["-agentos-token", "proof-token", "-agentos.baseURL", "http://127.0.0.1:8767",
                               "-agentos-tab", "builds", "-agentos-build", "fixture-build", "-agentos-intent-trace", "1"]
        app.launch()
        XCTAssertTrue(app.navigationBars["Intent trace"].waitForExistence(timeout: 15))
        let requirement = app.staticTexts["Required proof: Browser observation"]
        for _ in 0..<4 where !requirement.isHittable { app.swipeUp() }
        XCTAssertTrue(requirement.isHittable)
        XCTAssertTrue(app.staticTexts.matching(NSPredicate(format: "label CONTAINS %@", "click #update")).firstMatch.exists)
        XCTAssertFalse(app.buttons["confirm-build-result"].exists)
        try capture("intent-proof-during-execution")
    }

    @MainActor
    func testMissingReviewCreatesFollowupWithoutClaimingCompletion() async throws {
        var reset = URLRequest(url: URL(string: "http://127.0.0.1:8767/api/v1/intent-fixture/missing")!)
        reset.httpMethod = "POST"
        let (_, response) = try await URLSession.shared.data(for: reset)
        XCTAssertEqual((response as? HTTPURLResponse)?.statusCode, 200)
        let app = XCUIApplication()
        app.launchArguments = ["-agentos-token", "proof-token", "-agentos.baseURL", "http://127.0.0.1:8767",
                               "-agentos-tab", "builds", "-agentos-build", "fixture-build", "-agentos-intent-trace", "1"]
        app.launch()
        XCTAssertTrue(app.navigationBars["Intent trace"].waitForExistence(timeout: 15))
        XCTAssertTrue(app.staticTexts["Incomplete"].exists)
        let create = app.buttons["create-verification-followup"]
        for _ in 0..<5 where !create.isHittable { app.swipeUp() }
        XCTAssertTrue(create.isHittable)
        create.tap()
        XCTAssertTrue(app.staticTexts["Please retry creating the Work note."].waitForExistence(timeout: 5))
        XCTAssertTrue(create.isEnabled)
        try capture("completion-followup-error")
        create.tap()
        let open = app.buttons["Open verification follow-up"]
        XCTAssertTrue(open.waitForExistence(timeout: 8))
        try capture("completion-followup-created")
        open.tap()
        XCTAssertTrue(app.navigationBars["Work"].waitForExistence(timeout: 8))
        XCTAssertTrue(app.staticTexts.matching(NSPredicate(format: "label CONTAINS %@",
            "Verify outstanding requirements from Build fixture-build")).firstMatch.waitForExistence(timeout: 5))
        try capture("completion-followup-work")
    }

    @MainActor
    func testConfirmationFailureRetryAndRefreshedResult() async throws {
        var reset = URLRequest(url: URL(string: "http://127.0.0.1:8767/api/v1/intent-fixture/reset")!)
        reset.httpMethod = "POST"
        let (_, response) = try await URLSession.shared.data(for: reset)
        XCTAssertEqual((response as? HTTPURLResponse)?.statusCode, 200)
        let app = XCUIApplication()
        app.launchArguments = ["-agentos-token", "proof-token", "-agentos.baseURL", "http://127.0.0.1:8767",
                               "-agentos-tab", "builds", "-agentos-build", "fixture-build", "-agentos-intent-trace", "1"]
        app.launch()
        XCTAssertTrue(app.navigationBars["Intent trace"].waitForExistence(timeout: 15))
        XCTAssertTrue(app.staticTexts["Required evidence complete"].exists)
        let confirm = app.buttons["confirm-build-result"]
        XCTAssertTrue(confirm.waitForExistence(timeout: 5))
        confirm.tap()
        XCTAssertTrue(app.staticTexts["The result changed. Reload it before confirming."].waitForExistence(timeout: 5))
        XCTAssertTrue(confirm.isEnabled)
        try capture("intent-confirmation-error")
        app.buttons["Reload result"].tap()
        confirm.tap()
        XCTAssertTrue(confirm.waitForNonExistence(timeout: 8))
        XCTAssertFalse(app.staticTexts["The result changed. Reload it before confirming."].exists)
        try capture("intent-confirmation-recorded")
        let criterion = app.staticTexts["Supported by review"]
        for _ in 0..<6 where !criterion.isHittable { app.swipeUp() }
        XCTAssertTrue(criterion.isHittable)
        let files = app.buttons["Affected files"]
        for _ in 0..<4 where !files.isHittable { app.swipeUp() }
        files.tap()
        XCTAssertTrue(app.staticTexts["renamed.txt"].waitForExistence(timeout: 3))
        try capture("intent-criterion-files")
    }

    @MainActor
    private func capture(_ name: String) throws {
        let directory = URL(fileURLWithPath: "/tmp/agentos-intent-ui-proof")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let shot = XCUIScreen.main.screenshot()
        let attachment = XCTAttachment(screenshot: shot)
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
        try shot.pngRepresentation.write(to: directory.appendingPathComponent("\(name).png"))
    }
}
