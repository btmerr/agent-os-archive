import XCTest

/// Run with `python3 -B -m tests.notification_preferences_fixture` on localhost:8767.
final class NotificationPreferencesUITests: XCTestCase {
    private let quietRefusal =
        "Not saved. Use 24-hour HH:MM-HH:MM with a different start and end, such as 22:00-07:00."
    private let proofDirectory = URL(
        fileURLWithPath: "/tmp/agentos-notification-preferences-ui-proof",
        isDirectory: true)

    override func setUpWithError() throws {
        continueAfterFailure = false
        try FileManager.default.createDirectory(
            at: proofDirectory, withIntermediateDirectories: true)
    }

    @MainActor
    func testSavesQuietWindowThenShowsTheRefusalForAnInvalidOne() async throws {
        var reset = URLRequest(url: try XCTUnwrap(URL(
            string: "http://127.0.0.1:8767/api/v1/notification-fixture/reset")))
        reset.httpMethod = "POST"
        let (_, response) = try await URLSession.shared.data(for: reset)
        XCTAssertEqual((response as? HTTPURLResponse)?.statusCode, 200)

        let app = launchApp([
            "-agentos-tab", "work",
            "-agentos-operator", "settings",
            "-agentos-settings", "notifications",
        ])
        XCTAssertTrue(app.navigationBars["Settings"].waitForExistence(timeout: 12))
        for tier in ["BLOCKED", "NEEDS-YOU", "FYI"] {
            XCTAssertTrue(app.staticTexts[tier].waitForExistence(timeout: 8), tier)
        }
        XCTAssertTrue(app.staticTexts["Always on. Always interrupts. This cannot be turned off."].exists)
        XCTAssertEqual(app.switches.count, 0, "always-on rules are stated, never toggled")
        try capture("01-notification-rules")

        let quiet = app.textFields["notify-quiet_hours"]
        let timezone = app.textFields["notify-timezone"]
        scrollTo(quiet, in: app)
        replaceText(in: quiet, with: "22:00-07:00\n")
        scrollTo(timezone, in: app)
        replaceText(in: timezone, with: "America/New_York\n")
        let save = app.buttons["notify-save"]
        scrollTo(save, in: app)
        save.tap()

        let status = app.staticTexts["notify-status"]
        XCTAssertTrue(status.waitForExistence(timeout: 8))
        XCTAssertEqual(status.label, "Saved.")
        let quietStatus = app.staticTexts["notify-quiet-status"]
        XCTAssertTrue(quietStatus.label.contains("22:00-07:00 America/New_York"), quietStatus.label)
        XCTAssertEqual(quiet.value as? String, "22:00-07:00")
        XCTAssertEqual(timezone.value as? String, "America/New_York")
        let saved = try await json(at: "/api/agent/v1/notifications/preferences")
        let window = try XCTUnwrap(saved["quiet_hours"] as? [String: Any])
        XCTAssertEqual(window["window"] as? String, "22:00-07:00")
        XCTAssertEqual(window["timezone"] as? String, "America/New_York")
        try capture("02-quiet-window-saved")

        scrollTo(quiet, in: app)
        replaceText(in: quiet, with: "25:00-07:00\n")
        scrollTo(save, in: app)
        save.tap()

        let refusal = app.staticTexts[quietRefusal]
        XCTAssertTrue(refusal.waitForExistence(timeout: 8))
        XCTAssertEqual(app.staticTexts["notify-status"].label, "Not saved.")
        XCTAssertEqual(quiet.value as? String, "25:00-07:00")
        let unchanged = try await json(at: "/api/agent/v1/notifications/preferences")
        XCTAssertEqual((unchanged["quiet_hours"] as? [String: Any])?["window"] as? String,
                       "22:00-07:00")
        try capture("03-quiet-window-refused")
    }

    @MainActor
    private func launchApp(_ additionalArguments: [String]) -> XCUIApplication {
        let app = XCUIApplication()
        app.launchArguments = [
            "-agentos-token", "proof-token",
            "-agentos.baseURL", "http://127.0.0.1:8767",
        ] + additionalArguments
        app.launch()
        return app
    }

    /// Taps at the trailing edge so the caret lands after the current text,
    /// deletes it, then types the replacement.
    @MainActor
    private func replaceText(in field: XCUIElement, with text: String) {
        XCTAssertTrue(field.waitForExistence(timeout: 5))
        field.coordinate(withNormalizedOffset: CGVector(dx: 0.95, dy: 0.5)).tap()
        let current = (field.value as? String) ?? ""
        let placeholder = field.placeholderValue ?? ""
        let length = current == placeholder ? 0 : current.count
        field.typeText(String(repeating: XCUIKeyboardKey.delete.rawValue, count: length) + text)
    }

    @MainActor
    private func scrollTo(_ element: XCUIElement, in app: XCUIApplication) {
        XCTAssertTrue(element.waitForExistence(timeout: 5))
        for _ in 0..<6 where !element.isHittable {
            app.swipeUp()
        }
        for _ in 0..<6 where !element.isHittable {
            app.swipeDown()
        }
        XCTAssertTrue(element.isHittable)
    }

    private func json(at path: String) async throws -> [String: Any] {
        let url = try XCTUnwrap(URL(string: "http://127.0.0.1:8767\(path)"))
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
