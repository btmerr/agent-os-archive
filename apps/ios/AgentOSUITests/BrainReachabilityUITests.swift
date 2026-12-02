import XCTest

/// Run against `verify_work_browser.py --serve-only`. Port 8769 must have no
/// listener: the first test proves what the Operations card says when the
/// Brain cannot be reached at all.
final class BrainReachabilityUITests: XCTestCase {
    private let proofDirectory = URL(
        fileURLWithPath: "/tmp/agentos-brain-reachability-ui-proof",
        isDirectory: true)

    override func setUpWithError() throws {
        continueAfterFailure = false
        try FileManager.default.createDirectory(
            at: proofDirectory,
            withIntermediateDirectories: true)
    }

    /// A Brain we could not reach is not a Brain that is off.
    @MainActor
    func testUnreachableServerIsNotReportedAsBrainOff() throws {
        let app = launchApp(baseURL: "http://127.0.0.1:8769")
        XCTAssertTrue(app.navigationBars["Operations"].waitForExistence(timeout: 12))

        let unreachable = app.staticTexts["Brain unreachable"]
        XCTAssertTrue(unreachable.waitForExistence(timeout: 12))
        XCTAssertTrue(app.staticTexts["Unknown"].exists)
        XCTAssertFalse(app.staticTexts["Brain off"].exists)
        XCTAssertFalse(app.staticTexts["Failed, failed"].exists)
        XCTAssertTrue(app.staticTexts[
            "Agent OS couldn’t be reached. Check the server address and your network."
        ].exists)
        try capture("01-brain-unreachable")
    }

    /// A fresh status is shown as-is; nothing reads as unreachable or stale.
    @MainActor
    func testFreshStatusReadsLive() throws {
        let app = launchApp(baseURL: "http://127.0.0.1:8767")
        XCTAssertTrue(app.navigationBars["Operations"].waitForExistence(timeout: 12))
        // StatusToken speaks its state with a role suffix ("Running, active").
        let running = app.staticTexts["Running, active"]
        XCTAssertTrue(running.waitForExistence(timeout: 12))
        let labels = app.staticTexts.allElementsBoundByIndex.map(\.label)
        XCTAssertTrue(labels.contains { $0.hasSuffix("· interactive") },
                      labels.joined(separator: " | "))
        XCTAssertFalse(labels.contains { $0.hasPrefix("last known") })
        XCTAssertFalse(app.staticTexts["Failed, failed"].exists)
        XCTAssertFalse(app.staticTexts["Brain unreachable"].exists)
        XCTAssertFalse(app.staticTexts["Brain off"].exists)
        try capture("02-brain-live")
    }

    @MainActor
    private func launchApp(baseURL: String) -> XCUIApplication {
        let app = XCUIApplication()
        app.launchArguments = [
            "-agentos-token", "proof-token",
            "-agentos.baseURL", baseURL,
            "-agentos-tab", "work",
            "-agentos-operator", "operations",
        ]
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
