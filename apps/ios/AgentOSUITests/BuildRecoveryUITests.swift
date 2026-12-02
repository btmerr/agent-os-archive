import XCTest

/// Run against `verify_work_browser.py --serve-only --all-build-states`.
final class BuildRecoveryUITests: XCTestCase {
    private let proofDirectory = URL(
        fileURLWithPath: "/tmp/agentos-build-recovery-ui-proof",
        isDirectory: true)

    override func setUpWithError() throws {
        continueAfterFailure = false
        try FileManager.default.createDirectory(
            at: proofDirectory,
            withIntermediateDirectories: true)
    }

    @MainActor
    func testFailedBuildRecoveryOpensItsSourceWork() throws {
        let app = launchFailedBuild()

        XCTAssertTrue(app.navigationBars["Build"].waitForExistence(timeout: 12))
        XCTAssertTrue(app.staticTexts["Couldn’t finish"].waitForExistence(timeout: 5))
        let sourceWork = app.buttons["View source Work"]
        XCTAssertTrue(sourceWork.waitForExistence(timeout: 5))
        XCTAssertTrue(sourceWork.isHittable)
        try capture("failed-build-recovery")

        sourceWork.tap()
        XCTAssertTrue(app.navigationBars["Work"].waitForExistence(timeout: 8))
        XCTAssertTrue(app.staticTexts[
            "Research/backfill quality mode"
        ].waitForExistence(timeout: 5))
        try capture("failed-build-source-work")
    }

    @MainActor
    func testFailedBuildRecoveryReflowsAtAccessibilitySize() throws {
        let app = launchFailedBuild(accessibilitySize: true)

        XCTAssertTrue(app.navigationBars["Build"].waitForExistence(timeout: 12))
        XCTAssertTrue(app.staticTexts["Couldn’t finish"].waitForExistence(timeout: 5))
        try capture("01-failed-build-accessibility-top")

        let recovery = app.staticTexts[
            "Review the failed checks, revise the Work, and try again."
        ]
        for _ in 0..<8 where !recovery.isHittable {
            app.swipeUp()
        }
        XCTAssertTrue(recovery.isHittable)
        let sourceWork = app.buttons["View source Work"]
        for _ in 0..<4 where !sourceWork.isHittable {
            app.swipeUp()
        }
        XCTAssertTrue(sourceWork.isHittable)
        try capture("02-failed-build-accessibility-recovery")

        let fullOutcome = app.staticTexts[
            "Deliver the complete digest-bound Build specification without "
            + "shortening a single owner-approved detail."
        ]
        for _ in 0..<8 where !fullOutcome.isHittable {
            app.swipeUp()
        }
        XCTAssertTrue(fullOutcome.isHittable)
        XCTAssertFalse(app.buttons["Read full outcome"].exists)
        app.swipeUp()
        try capture("03-failed-build-accessibility-outcome")
    }

    @MainActor
    func testFailedBuildKeepsOutcomeDisclosureAtStandardSize() throws {
        let app = launchFailedBuild()

        XCTAssertTrue(app.navigationBars["Build"].waitForExistence(timeout: 12))
        let fullOutcome = app.buttons["Read full outcome"]
        for _ in 0..<8 where !fullOutcome.isHittable {
            app.swipeUp()
        }
        XCTAssertTrue(fullOutcome.isHittable)
        fullOutcome.tap()

        XCTAssertTrue(
            app.navigationBars["Requested outcome"].waitForExistence(timeout: 5))
        XCTAssertTrue(app.staticTexts[
            "Deliver the complete digest-bound Build specification without "
            + "shortening a single owner-approved detail."
        ].waitForExistence(timeout: 3))
    }

    @MainActor
    private func launchFailedBuild(
        accessibilitySize: Bool = false
    ) -> XCUIApplication {
        let app = XCUIApplication()
        app.launchArguments = [
            "-agentos-token", "proof-token",
            "-agentos.baseURL", "http://127.0.0.1:8767",
            "-agentos-tab", "builds",
            "-agentos-build", "M-BUILD-COULD-NOT-FINISH",
        ]
        if accessibilitySize {
            app.launchArguments += [
                "-UIPreferredContentSizeCategoryName",
                "UICTContentSizeCategoryAccessibilityXXL",
            ]
        }
        app.launch()
        return app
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
