import XCTest

/// Run against `verify_work_browser.py --serve-only`. A `/repo` command is
/// answered with a repository assignment (no turn id, an event id), and the
/// Brain status and thread served afterwards describe the new repository
/// with no assignment. The Brain screen must stay up through that change.
final class BrainRepositorySwitchUITests: XCTestCase {
    private let proofDirectory = URL(
        fileURLWithPath: "/tmp/agentos-brain-repository-switch-ui-proof",
        isDirectory: true)

    override func setUpWithError() throws {
        continueAfterFailure = false
        try FileManager.default.createDirectory(
            at: proofDirectory,
            withIntermediateDirectories: true)
    }

    @MainActor
    func testRepositorySwitchKeepsBrainScreenUp() throws {
        let app = XCUIApplication()
        app.launchArguments = [
            "-agentos-token", "proof-token",
            "-agentos.baseURL", "http://127.0.0.1:8767",
            "-agentos-tab", "work",
            "-agentos-operator", "brain",
        ]
        app.launch()

        XCTAssertTrue(app.navigationBars["Brain"].waitForExistence(timeout: 12))
        app.segmentedControls.buttons["Operator"].tap()
        XCTAssertTrue(app.staticTexts["Current assignment"].waitForExistence(timeout: 5))
        XCTAssertTrue(app.staticTexts[
            "Make every Agent OS surface clear and dependable."
        ].waitForExistence(timeout: 5))

        let composer = app.textFields["Message Operator"].exists
            ? app.textFields["Message Operator"]
            : app.textViews["Message Operator"]
        XCTAssertTrue(composer.waitForExistence(timeout: 5))
        composer.tap()
        composer.typeText("/repo agentos-js-trial")
        try capture("01-repo-command-typed")
        app.buttons["Send to Operator"].tap()

        // Receipt and the new thread entry carry the same sentence.
        XCTAssertTrue(app.staticTexts.matching(NSPredicate(
            format: "label == %@", "Brain moved to agentos-js-trial."
        )).firstMatch.waitForExistence(timeout: 10))
        XCTAssertEqual(app.state, .runningForeground)
        XCTAssertTrue(app.navigationBars["Brain"].exists)
        // Status and thread moved together: the new repository's dashboard,
        // no assignment, and none of the old repository's approval prompt.
        XCTAssertTrue(app.staticTexts["No active assignment"].waitForExistence(timeout: 5))
        XCTAssertFalse(app.staticTexts["Approval needed"].exists)
        XCTAssertFalse(app.staticTexts[
            "Make every Agent OS surface clear and dependable."
        ].exists)
        XCTAssertTrue(app.buttons["Set assignment"].exists)
        try capture("02-brain-after-repository-switch")

        // The Operations screen underneath re-renders with the moved status.
        let back = app.navigationBars["Brain"].buttons.firstMatch
        XCTAssertTrue(back.waitForExistence(timeout: 3))
        back.tap()
        XCTAssertTrue(app.navigationBars["Operator"].waitForExistence(timeout: 8))
        app.buttons["Operations"].firstMatch.tap()
        XCTAssertTrue(app.navigationBars["Operations"].waitForExistence(timeout: 8))
        XCTAssertTrue(app.descendants(matching: .any)[
            "Open Brain conversation"
        ].firstMatch.waitForExistence(timeout: 8))
        XCTAssertEqual(app.state, .runningForeground)
        try capture("03-operations-after-repository-switch")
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
