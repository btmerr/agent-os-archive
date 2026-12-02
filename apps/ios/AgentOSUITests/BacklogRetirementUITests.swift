import XCTest

final class BacklogRetirementUITests: XCTestCase {
    private let proofDirectory = URL(
        fileURLWithPath: "/tmp/agentos-backlog-ui-proof",
        isDirectory: true)

    override func setUpWithError() throws {
        continueAfterFailure = false
        try FileManager.default.createDirectory(
            at: proofDirectory,
            withIntermediateDirectories: true)
    }

    @MainActor
    func testCancelFailureAndRetryPreserveContext() throws {
        let app = XCUIApplication()
        app.launchArguments = [
            "-agentos-token", "proof-token",
            "-agentos.baseURL", "http://127.0.0.1:8767",
            "-agentos-operator", "backlog",
            "-agentos-backlog-detail", "1",
        ]
        app.launch()

        let detailTitle = app.navigationBars["Idea"]
        XCTAssertTrue(detailTitle.waitForExistence(timeout: 12))
        let menu = app.buttons["More actions for this idea"]
        XCTAssertTrue(menu.waitForExistence(timeout: 3))
        try capture("01-idea-detail")

        menu.tap()
        let removeMenuItem = app.buttons["Remove from Backlog"]
        XCTAssertTrue(removeMenuItem.waitForExistence(timeout: 3))
        try capture("02-actions-menu")
        removeMenuItem.tap()

        let alert = app.alerts["Remove from Backlog?"]
        XCTAssertTrue(alert.waitForExistence(timeout: 3))
        let reason = alert.textFields["Reason"]
        let remove = alert.buttons["Remove"]
        XCTAssertFalse(remove.isEnabled)
        try capture("03-confirmation-empty")

        alert.buttons["Cancel"].tap()
        XCTAssertTrue(detailTitle.waitForExistence(timeout: 3))

        menu.tap()
        XCTAssertTrue(removeMenuItem.waitForExistence(timeout: 3))
        removeMenuItem.tap()
        XCTAssertTrue(alert.waitForExistence(timeout: 3))
        reason.tap()
        reason.typeText("Captured elsewhere")
        XCTAssertTrue(remove.isEnabled)
        try capture("04-confirmation-ready")
        remove.tap()

        XCTAssertTrue(alert.waitForExistence(timeout: 5))
        XCTAssertTrue(
            alert.staticTexts["The Idea couldn’t be removed. Try again."]
                .waitForExistence(timeout: 3))
        XCTAssertEqual(reason.value as? String, "Captured elsewhere")
        try capture("05-recoverable-error")

        alert.buttons["Remove"].tap()
        let emptyState = app.staticTexts["No ideas yet"]
        XCTAssertTrue(emptyState.waitForExistence(timeout: 8))
        XCTAssertTrue(app.staticTexts["Idea removed from Backlog."].exists)
        try capture("06-retired-backlog")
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
