import XCTest

/// Run against `python3 -B -m tests.project_picker_fixture`. Eight core
/// checkouts sit at numbered paths, so each choice must carry its slug; the
/// slugless root keeps its last segment, and another host's root is absent.
final class ProjectPickerUITests: XCTestCase {
    private let proofDirectory = URL(
        fileURLWithPath: "/tmp/agentos-project-picker-ui-proof",
        isDirectory: true)

    override func setUpWithError() throws {
        continueAfterFailure = false
        try FileManager.default.createDirectory(
            at: proofDirectory,
            withIntermediateDirectories: true)
    }

    @MainActor
    func testProjectPickerLabelsRepositoriesBySlug() throws {
        let app = XCUIApplication()
        app.launchArguments = [
            "-agentos-token", "proof-token",
            "-agentos.baseURL", "http://127.0.0.1:8767",
            "-agentos-tab", "work",
            "-agentos-operator", "operations",
        ]
        app.launch()

        XCTAssertTrue(app.navigationBars["Operations"].waitForExistence(timeout: 12))
        let projectFocus = app.buttons["Project focus, All projects"]
        XCTAssertTrue(projectFocus.waitForExistence(timeout: 5))
        projectFocus.tap()
        XCTAssertTrue(app.buttons["All projects"].waitForExistence(timeout: 5))

        for index in 0..<8 {
            XCTAssertTrue(
                app.buttons["btmerr/agent-os-\(index)"].waitForExistence(timeout: 5),
                "numbered checkout \(index) must be labelled by its slug")
            XCTAssertFalse(
                app.buttons["\(index)"].exists,
                "numbered checkout \(index) must not be labelled by its path")
        }
        XCTAssertTrue(app.buttons["scratch"].exists)
        XCTAssertFalse(app.buttons["btmerr/notes"].exists)
        XCTAssertFalse(app.buttons["notes"].exists)
        try capture("project-picker-slugs")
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
