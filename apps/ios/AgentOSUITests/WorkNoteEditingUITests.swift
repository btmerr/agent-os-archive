import XCTest

/// Run each method against `verify_work_browser.py --serve-only`, selecting
/// `--canvas-save-result conflict` or `read-only` for the matching method.
final class WorkNoteEditingUITests: XCTestCase {
    private let draft = "Keep the owner’s question attached to this Work."
    private let proofDirectory = URL(
        fileURLWithPath: "/tmp/agentos-work-note-ui-proof",
        isDirectory: true)

    override func setUpWithError() throws {
        continueAfterFailure = false
        try FileManager.default.createDirectory(
            at: proofDirectory, withIntermediateDirectories: true)
    }

    @MainActor
    func testDraftSurvivesRelaunchAndSavesExactRevision() async throws {
        var app = launchApp()
        let field = try noteField(in: app)
        field.tap()
        field.typeText(draft)
        XCTAssertTrue(app.staticTexts["Unsaved on this device"].exists)

        app.terminate()
        app = launchApp()
        let restored = try noteField(in: app)
        XCTAssertEqual(restored.value as? String, draft)
        app.buttons["Save context"].tap()
        XCTAssertTrue(app.staticTexts["Saved · Revision 2"].waitForExistence(
            timeout: 5))
        try capture("01-work-note-saved")

        let proof = try await json(at: "/api/v1/proof-state")
        let requests = try XCTUnwrap(proof["requests"] as? [[String: Any]])
        let revision = try XCTUnwrap(requests.last {
            $0["operation"] as? String == "revise"
        })
        XCTAssertEqual(revision["provided_digest"] as? String, "digest-work-1")
        XCTAssertEqual(revision["draft_question"] as? String, draft)
    }

    @MainActor
    func testConflictKeepsDraftAndOffersReload() throws {
        let app = launchApp()
        let field = try noteField(in: app)
        field.tap()
        field.typeText(draft)
        app.buttons["Save context"].tap()
        XCTAssertTrue(app.staticTexts[
            "Changed elsewhere. Your draft is still here."
        ].waitForExistence(timeout: 5))
        XCTAssertTrue(app.buttons["Reload"].exists)
        XCTAssertEqual(field.value as? String, draft)
        XCTAssertFalse(app.buttons["Save context"].isEnabled)
        try capture("02-work-note-conflict")
    }

    @MainActor
    func testReadOnlyFailureKeepsDraftWithoutRetrying() throws {
        let app = launchApp()
        let field = try noteField(in: app)
        field.tap()
        field.typeText(draft)
        app.buttons["Save context"].tap()
        XCTAssertTrue(app.staticTexts[
            "This Work is read-only. Your draft is kept on this device."
        ].waitForExistence(timeout: 5))
        XCTAssertEqual(field.value as? String, draft)
        XCTAssertFalse(app.buttons["Try Again"].exists)
        XCTAssertFalse(app.buttons["Save context"].isEnabled)
        try capture("03-work-note-read-only")
    }

    @MainActor
    func testHandleItSavesDraftBeforePlanning() async throws {
        let app = launchApp()
        let field = try noteField(in: app)
        field.tap()
        field.typeText(draft)
        app.swipeUp()

        let handle = app.buttons["Handle it"]
        for _ in 0..<6 where !handle.isHittable { app.swipeUp() }
        XCTAssertTrue(handle.waitForExistence(timeout: 5))
        handle.tap()

        let start = app.buttons["Start planning"]
        XCTAssertTrue(start.waitForExistence(timeout: 5))
        XCTAssertTrue(app.staticTexts.matching(NSPredicate(
            format: "label CONTAINS %@", "Revision 2 in ANOTHER-REPOSITORY"
        )).firstMatch.exists)
        start.tap()
        XCTAssertTrue(app.staticTexts["Getting ready"].waitForExistence(
            timeout: 8))

        let proof = try await json(at: "/api/v1/proof-state")
        let requests = try XCTUnwrap(proof["requests"] as? [[String: Any]])
        let revision = try XCTUnwrap(requests.last {
            $0["operation"] as? String == "revise"
        })
        let handoff = try XCTUnwrap(requests.last {
            $0["operation"] as? String == "handle"
        })
        XCTAssertEqual(revision["draft_question"] as? String, draft)
        XCTAssertEqual(handoff["provided_digest"] as? String, "digest-work-2")
        XCTAssertEqual(handoff["expected_digest"] as? String, "digest-work-2")
    }

    @MainActor
    private func launchApp() -> XCUIApplication {
        let app = XCUIApplication()
        app.launchArguments = [
            "-agentos-token", "proof-token",
            "-agentos.baseURL", "http://127.0.0.1:8767",
            "-agentos-tab", "work",
            "-agentos-work", "idea-I-WORK-1",
        ]
        app.launch()
        return app
    }

    @MainActor
    private func noteField(in app: XCUIApplication) throws -> XCUIElement {
        XCTAssertTrue(app.navigationBars["Work"].waitForExistence(timeout: 12))
        let field = app.textFields["work-note-draft"]
        XCTAssertTrue(field.waitForExistence(timeout: 5))
        return field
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
