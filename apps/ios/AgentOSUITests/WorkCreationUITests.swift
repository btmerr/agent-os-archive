import XCTest

/// Run against `verify_work_browser.py --serve-only --empty-work
/// --work-create-result scripted`. Outcomes are keyed by the three unique
/// drafts so XCTest may execute these methods in any order.
final class WorkCreationUITests: XCTestCase {
    private let createdTitle = "Make native Work creation trustworthy"
    private let authTitle = "Auth failure keeps this Work draft"
    private let offlineTitle = "Offline failure keeps this Work draft"
    private let proofDirectory = URL(
        fileURLWithPath: "/tmp/agentos-work-create-ui-proof",
        isDirectory: true)

    override func setUpWithError() throws {
        continueAfterFailure = false
        try FileManager.default.createDirectory(
            at: proofDirectory,
            withIntermediateDirectories: true)
    }

    @MainActor
    func testValidationCancelFailureRetryAndSharedProjection() async throws {
        let app = launchApp()

        let addWork = app.navigationBars["Work"].buttons["Add Work"]
        XCTAssertTrue(addWork.waitForExistence(timeout: 12))
        addWork.tap()

        let newWork = app.navigationBars["New Work"]
        XCTAssertTrue(newWork.waitForExistence(timeout: 5))
        let add = newWork.buttons["Add"]
        XCTAssertFalse(add.isEnabled)
        try capture("01-validation")

        let description = app.textFields["Work description"]
        XCTAssertTrue(description.waitForExistence(timeout: 3))
        description.tap()
        description.typeText(createdTitle)
        XCTAssertTrue(add.isEnabled)
        newWork.buttons["Cancel"].tap()

        XCTAssertTrue(addWork.waitForExistence(timeout: 5))
        XCTAssertFalse(app.staticTexts[createdTitle].exists)
        try capture("02-cancelled")

        addWork.tap()
        XCTAssertTrue(newWork.waitForExistence(timeout: 5))
        let retryDescription = app.textFields["Work description"]
        retryDescription.tap()
        retryDescription.typeText(createdTitle)
        XCTAssertTrue(add.isEnabled)
        add.tap()

        let error = app.staticTexts[
            "Work not added. Agent OS couldn’t complete this request. "
                + "Try again in a moment."
        ]
        XCTAssertTrue(error.waitForExistence(timeout: 5))
        XCTAssertEqual(retryDescription.value as? String, createdTitle)
        XCTAssertTrue(add.isEnabled)
        try capture("03-recoverable-error")

        add.tap()
        XCTAssertTrue(app.staticTexts[createdTitle].waitForExistence(timeout: 8))
        XCTAssertFalse(newWork.exists)
        try capture("04-native-created-work")

        let proof = try await json(at: "/api/v1/proof-state")
        let requests = try XCTUnwrap(proof["requests"] as? [[String: Any]])
            .filter {
                $0["operation"] as? String == "create_work"
                    && $0["text"] as? String == createdTitle
            }
        XCTAssertEqual(requests.count, 2)
        XCTAssertEqual(requests[0]["agent"] as? Bool, true)
        XCTAssertEqual(
            requests[0]["idempotency_key"] as? String,
            requests[1]["idempotency_key"] as? String)

        let page = try await json(at: "/api/v1/work")
        let work = try XCTUnwrap(page["work"] as? [[String: Any]])
        let created = try XCTUnwrap(work.first {
            $0["work_id"] as? String == "idea-I-CREATED"
        })
        XCTAssertEqual(created["title"] as? String, createdTitle)
        let source = try XCTUnwrap(created["source_ref"] as? [String: Any])
        XCTAssertEqual(source["id"] as? String, "I-CREATED")
        XCTAssertEqual(source["kind"] as? String, "idea")
    }

    @MainActor
    func testAuthenticationFailurePreservesDraft() throws {
        let app = launchApp()
        let description = try openNewWork(in: app)
        description.typeText(authTitle)
        app.navigationBars["New Work"].buttons["Add"].tap()

        let error = app.staticTexts[
            "Work not added. Your Agent OS token was rejected. "
                + "Update it in Operator settings."
        ]
        XCTAssertTrue(error.waitForExistence(timeout: 5))
        XCTAssertEqual(description.value as? String, authTitle)
        XCTAssertTrue(app.navigationBars["New Work"].buttons["Add"].isEnabled)
        try capture("05-auth-failure-preserves-draft")
    }

    @MainActor
    func testOfflineFailurePreservesDraft() throws {
        let app = launchApp()
        let description = try openNewWork(in: app)
        description.typeText(offlineTitle)
        app.navigationBars["New Work"].buttons["Add"].tap()

        let error = app.staticTexts[
            "Work not added. Agent OS couldn’t be reached. "
                + "Check the server address and your network."
        ]
        XCTAssertTrue(error.waitForExistence(timeout: 8))
        XCTAssertEqual(description.value as? String, offlineTitle)
        XCTAssertTrue(app.navigationBars["New Work"].buttons["Add"].isEnabled)
        try capture("06-offline-preserves-draft")
    }

    @MainActor
    private func launchApp() -> XCUIApplication {
        let app = XCUIApplication()
        app.launchArguments = [
            "-agentos-token", "proof-token",
            "-agentos.baseURL", "http://127.0.0.1:8767",
            "-agentos-work", "list",
        ]
        app.launch()
        return app
    }

    @MainActor
    private func openNewWork(in app: XCUIApplication) throws -> XCUIElement {
        let addWork = app.navigationBars["Work"].buttons["Add Work"]
        XCTAssertTrue(addWork.waitForExistence(timeout: 12))
        addWork.tap()
        XCTAssertTrue(app.navigationBars["New Work"].waitForExistence(timeout: 5))
        let description = app.textFields["Work description"]
        XCTAssertTrue(description.waitForExistence(timeout: 3))
        description.tap()
        return description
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
