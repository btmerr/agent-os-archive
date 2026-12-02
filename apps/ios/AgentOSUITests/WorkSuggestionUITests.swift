import XCTest

/// Run each method against `verify_work_browser.py --serve-only`, selecting
/// `--canvas-save-result conflict` or `read-only` for the matching method.
final class WorkSuggestionUITests: XCTestCase {
    private let suggestion =
        "Keep the research exception narrow and preserve live quality."
    private let question = "Which live-quality checks must remain unchanged?"
    private let proofDirectory = URL(
        fileURLWithPath: "/tmp/agentos-work-suggestion-ui-proof",
        isDirectory: true)

    override func setUpWithError() throws {
        continueAfterFailure = false
        try FileManager.default.createDirectory(
            at: proofDirectory, withIntermediateDirectories: true)
    }

    @MainActor
    func testAskAddsQuestionToUnsavedDraftWithoutUsingSuggestion() async throws {
        defer { cleanupLocalDraft() }
        let app = launchApp()
        let ask = try revealButton("Ask about this", in: app)
        ask.tap()

        let field = app.textFields["work-note-draft"]
        XCTAssertTrue(field.waitForExistence(timeout: 5))
        let value = try XCTUnwrap(field.value as? String)
        XCTAssertTrue(value.contains(question))
        XCTAssertEqual(value.components(separatedBy: question).count - 1, 1)
        XCTAssertTrue(app.staticTexts["Unsaved on this device"].exists)
        dismissKeyboard(in: app)

        let proof = try await proofState()
        let requests = try XCTUnwrap(proof["requests"] as? [[String: Any]])
        XCTAssertFalse(requests.contains {
            $0["operation"] as? String == "accept_suggestion"
        })
        try capture("01-work-suggestion-ask")
    }

    @MainActor
    func testUseAndUndoAppendExactNativeRevisions() async throws {
        defer { cleanupLocalDraft() }
        let app = launchApp()
        let use = try revealButton("Use suggestion", in: app)
        use.tap()

        let undo = try revealButton("Undo suggestion", in: app)
        XCTAssertTrue(app.staticTexts["Accepted context"].exists)
        XCTAssertTrue(app.staticTexts[suggestion].exists)
        XCTAssertTrue(app.staticTexts["Added to accepted context."].exists)
        try capture("02-work-suggestion-used")

        var proof = try await proofState()
        var requests = try XCTUnwrap(proof["requests"] as? [[String: Any]])
        let accepted = try XCTUnwrap(requests.last {
            $0["operation"] as? String == "accept_suggestion"
        })
        XCTAssertEqual(accepted["provided_digest"] as? String, "digest-work-1")
        XCTAssertEqual(accepted["expected_digest"] as? String, "digest-work-1")
        XCTAssertEqual(accepted["agent"] as? Bool, true)
        XCTAssertEqual(accepted["authorization"] as? String,
                       "Bearer proof-token")

        undo.tap()
        _ = try revealButton("Use suggestion", in: app)
        try capture("03-work-suggestion-undone")

        proof = try await proofState()
        requests = try XCTUnwrap(proof["requests"] as? [[String: Any]])
        let undone = try XCTUnwrap(requests.last {
            $0["operation"] as? String == "undo"
        })
        XCTAssertEqual(undone["provided_digest"] as? String, "digest-work-2")
        XCTAssertEqual(undone["expected_digest"] as? String, "digest-work-2")
        XCTAssertEqual(undone["agent"] as? Bool, true)
        XCTAssertEqual(undone["authorization"] as? String,
                       "Bearer proof-token")
    }

    @MainActor
    func testConflictStopsWithoutRepeatingAndOffersReload() async throws {
        defer { cleanupLocalDraft() }
        let app = launchApp()
        let use = try revealButton("Use suggestion", in: app)
        use.tap()

        XCTAssertTrue(app.staticTexts[
            "This Work changed elsewhere. Nothing was repeated."
        ].waitForExistence(timeout: 5))
        XCTAssertTrue(app.buttons["Reload"].exists)
        XCTAssertFalse(app.buttons["Use suggestion"].isEnabled)

        let proof = try await proofState()
        let requests = try XCTUnwrap(proof["requests"] as? [[String: Any]])
        XCTAssertEqual(requests.filter {
            $0["operation"] as? String == "accept_suggestion"
        }.count, 1)
        try capture("04-work-suggestion-conflict")
    }

    @MainActor
    func testReadOnlyStopsWithoutOfferingRetry() async throws {
        defer { cleanupLocalDraft() }
        let app = launchApp()
        let use = try revealButton("Use suggestion", in: app)
        use.tap()

        XCTAssertTrue(app.staticTexts[
            "This Work is read-only. No suggestion was changed."
        ].waitForExistence(timeout: 5))
        XCTAssertFalse(app.buttons["Use suggestion"].isEnabled)
        XCTAssertFalse(app.buttons["Try Again"].exists)

        let proof = try await proofState()
        let requests = try XCTUnwrap(proof["requests"] as? [[String: Any]])
        XCTAssertEqual(requests.filter {
            $0["operation"] as? String == "accept_suggestion"
        }.count, 1)
        try capture("05-work-suggestion-read-only")
    }

    @MainActor
    private func launchApp() -> XCUIApplication {
        let app = XCUIApplication()
        app.launchArguments = [
            "-agentos-token", "proof-token",
            "-agentos.baseURL", "http://127.0.0.1:8767",
            "-agentos-tab", "work",
            "-agentos-work", "idea-I-WORK-1",
            "-agentos-clear-work-note-draft", "1",
        ]
        app.launch()
        XCTAssertTrue(app.navigationBars["Work"].waitForExistence(timeout: 12))
        return app
    }

    @MainActor
    private func cleanupLocalDraft() {
        let app = XCUIApplication()
        app.launchArguments = [
            "-agentos-token", "proof-token",
            "-agentos.baseURL", "http://127.0.0.1:8767",
            "-agentos-tab", "work",
            "-agentos-work", "idea-I-WORK-1",
            "-agentos-clear-work-note-draft", "1",
        ]
        app.launch()
        _ = app.navigationBars["Work"].waitForExistence(timeout: 3)
        app.terminate()
    }

    @MainActor
    private func revealButton(
        _ label: String, in app: XCUIApplication
    ) throws -> XCUIElement {
        let button = app.buttons[label]
        XCTAssertTrue(button.waitForExistence(timeout: 5))
        for _ in 0..<8 {
            let frame = button.frame
            let aboveComposer = frame.maxY < app.frame.maxY - 180
            if button.isHittable && frame.minY > 80 && aboveComposer { break }
            app.swipeUp()
        }
        XCTAssertTrue(button.isHittable)
        return button
    }

    private func proofState() async throws -> [String: Any] {
        let url = try XCTUnwrap(URL(
            string: "http://127.0.0.1:8767/api/v1/proof-state"))
        let (data, response) = try await URLSession.shared.data(from: url)
        XCTAssertEqual((response as? HTTPURLResponse)?.statusCode, 200)
        return try XCTUnwrap(
            JSONSerialization.jsonObject(with: data) as? [String: Any])
    }

    @MainActor
    private func dismissKeyboard(in app: XCUIApplication) {
        let tutorial = app.buttons["Continue"]
        if tutorial.waitForExistence(timeout: 1) { tutorial.tap() }
        for _ in 0..<3 where app.keyboards.count > 0 { app.swipeDown() }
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
