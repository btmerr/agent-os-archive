import UIKit
import XCTest

/// Run against `verify_work_browser.py --serve-only` on an iPad simulator
/// whose Reduce Motion setting is enabled, except
/// `testCompareAndUndoCanvasRevision`, which runs against
/// `python -B -m tests.canvas_revision_fixture`.
final class CanvasInteractionUITests: XCTestCase {
    private let proofDirectory = URL(
        fileURLWithPath: "/tmp/agentos-canvas-interaction-ui-proof",
        isDirectory: true)

    override func setUpWithError() throws {
        continueAfterFailure = false
        try FileManager.default.createDirectory(
            at: proofDirectory,
            withIntermediateDirectories: true)
    }

    @MainActor
    func testDragAndArrowKeyPersistWithReducedMotion() async throws {
        XCTAssertTrue(
            UIAccessibility.isReduceMotionEnabled,
            "Enable Reduce Motion on the proof simulator before this test.")

        let app = XCUIApplication()
        app.launchArguments = [
            "-agentos-token", "proof-token",
            "-agentos.baseURL", "http://127.0.0.1:8767",
            "-agentos-tab", "work",
            "-agentos-work", "idea-I-WORK-1",
            "-agentos-work-canvas", "1",
        ]
        app.launch()

        XCTAssertTrue(app.navigationBars["Canvas"].waitForExistence(timeout: 12))
        let card = app.descendants(matching: .any)[
            "canvas-section-section-2"]
        XCTAssertTrue(card.waitForExistence(timeout: 5))
        XCTAssertTrue(app.buttons["Move right"].waitForExistence(timeout: 5))
        try capture("01-canvas-selected")

        let start = card.coordinate(
            withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5))
        let end = start.withOffset(CGVector(dx: 72, dy: 48))
        start.press(forDuration: 0.2, thenDragTo: end)
        XCTAssertTrue(app.staticTexts[
            "Saved · Revision 2"
        ].waitForExistence(timeout: 8))
        let dragged = try await latestCanvasItem()
        XCTAssertGreaterThan(dragged.x, 24)
        XCTAssertGreaterThan(dragged.y, 24)
        try capture("02-canvas-dragged")

        app.typeKey(.rightArrow, modifierFlags: [])
        XCTAssertTrue(app.staticTexts[
            "Saved · Revision 3"
        ].waitForExistence(timeout: 8))
        let keyboardMoved = try await latestCanvasItem()
        XCTAssertEqual(keyboardMoved.x, dragged.x + 20)
        XCTAssertEqual(keyboardMoved.y, dragged.y)
        try capture("03-canvas-keyboard-moved")
    }

    @MainActor
    func testCanvasNoteSurvivesSaveAndRelaunch() async throws {
        let app = XCUIApplication()
        app.launchArguments = [
            "-agentos-token", "proof-token",
            "-agentos.baseURL", "http://127.0.0.1:8767",
            "-agentos-tab", "work",
            "-agentos-work", "idea-I-WORK-1",
            "-agentos-work-canvas", "1",
        ]
        app.launch()
        let card = app.descendants(matching: .any)["canvas-section-section-2"]
        XCTAssertTrue(card.waitForExistence(timeout: 12))
        card.tap()
        app.buttons["Add note"].tap()
        let editor = app.textViews["canvas-note-editor"]
        XCTAssertTrue(editor.waitForExistence(timeout: 5))
        editor.tap()
        let note = "Check the iPad layout before handoff."
        editor.typeText(note)
        app.buttons["Save note"].tap()
        XCTAssertTrue(app.staticTexts["Saved · Revision 2"].waitForExistence(timeout: 8))
        let saved = try await latestCanvasItem()
        XCTAssertEqual(saved.note, note)
        XCTAssertTrue(card.label.contains(note))

        app.terminate()
        app.launch()
        XCTAssertTrue(card.waitForExistence(timeout: 12))
        XCTAssertTrue(card.label.contains(note))
        XCTAssertTrue(app.buttons["Edit note"].waitForExistence(timeout: 5))
    }

    @MainActor
    func testLandscapeCanvasUsesTheNativeSplitWorkspace() throws {
        XCUIDevice.shared.orientation = .landscapeLeft
        defer { XCUIDevice.shared.orientation = .portrait }

        let app = XCUIApplication()
        app.launchArguments = [
            "-agentos-token", "proof-token",
            "-agentos.baseURL", "http://127.0.0.1:8767",
            "-agentos-tab", "work",
            "-agentos-work", "idea-I-WORK-1",
            "-agentos-work-canvas", "1",
        ]
        app.launch()

        XCTAssertTrue(app.navigationBars["Canvas"].waitForExistence(timeout: 12))
        XCTAssertTrue(app.descendants(matching: .any)[
            "canvas-section-section-2"].waitForExistence(timeout: 5))
        XCTAssertTrue(app.buttons["Move right"].waitForExistence(timeout: 5))
        try capture("04-canvas-landscape")
    }

    /// Run against `python -B -m tests.canvas_revision_fixture` on
    /// 127.0.0.1:8767 with an iPad simulator.
    @MainActor
    func testCompareAndUndoCanvasRevision() async throws {
        var seed = URLRequest(url: try XCTUnwrap(URL(
            string: "http://127.0.0.1:8767/api/v1/canvas-fixture/history")))
        seed.httpMethod = "POST"
        let (_, response) = try await URLSession.shared.data(for: seed)
        XCTAssertEqual((response as? HTTPURLResponse)?.statusCode, 200)

        let app = XCUIApplication()
        app.launchArguments = [
            "-agentos-token", "proof-token",
            "-agentos.baseURL", "http://127.0.0.1:8767",
            "-agentos-tab", "work",
            "-agentos-work", "idea-I-WORK-1",
            "-agentos-work-canvas", "1",
        ]
        app.launch()

        XCTAssertTrue(app.navigationBars["Canvas"].waitForExistence(timeout: 12))
        let compare = button(app, labeled: "Compare with revision 1")
        XCTAssertTrue(compare.waitForExistence(timeout: 5))
        compare.tap()
        XCTAssertTrue(app.descendants(matching: .any)[
            "canvas-compare-panel"].waitForExistence(timeout: 5))
        for kind in ["moved", "added", "removed", "annotated"] {
            XCTAssertTrue(app.descendants(matching: .any)[
                "canvas-compare-\(kind)-heading"].exists)
            let rows = app.descendants(matching: .any).matching(NSPredicate(
                format: "identifier BEGINSWITH %@",
                "canvas-compare-\(kind)-row-"))
            XCTAssertEqual(rows.count, 1, "\(kind) rows")
        }
        XCTAssertTrue(app.staticTexts["canvas-compare-moved-row-section-2"]
            .label.contains("What must stay true"))
        XCTAssertTrue(app.staticTexts["canvas-compare-added-row-section-5"]
            .label.contains("Risks"))
        XCTAssertTrue(app.staticTexts["canvas-compare-removed-row-section-4"]
            .label.contains("Open questions"))
        XCTAssertTrue(app.staticTexts["canvas-compare-annotated-row-section-3"]
            .label.contains("How we’ll know"))
        try capture("05-canvas-compare-revision")

        let undo = button(app, labeled: "Undo arrangement")
        XCTAssertTrue(undo.exists)
        undo.tap()
        XCTAssertTrue(app.staticTexts[
            "Saved · Revision 3"
        ].waitForExistence(timeout: 8))
        XCTAssertFalse(button(app, labeled: "Undo arrangement").exists)
        XCTAssertTrue(button(app, labeled: "Compare with revision 2").exists)
        try capture("06-canvas-undo-arrangement")
    }

    @MainActor
    func testContextMenuMovePersistsCanvasPosition() async throws {
        let app = try launchIPadCanvas()
        let card = app.descendants(matching: .any)["canvas-section-section-2"]
        card.press(forDuration: 1)
        let move = app.buttons["canvas-context-move-right"]
        XCTAssertTrue(move.waitForExistence(timeout: 5))
        move.tap()
        XCTAssertTrue(app.staticTexts["Saved · Revision 2"].waitForExistence(timeout: 8))
        let saved = try await latestCanvasItem()
        XCTAssertEqual(saved.x, 44)
        XCTAssertEqual(saved.y, 24)
    }

    @MainActor
    func testCommandSelectionAndShiftArrowPersistCanvasPosition() async throws {
        let app = try launchIPadCanvas()
        app.descendants(matching: .any)["canvas-section-section-2"].tap()
        // No control is focused: the next card in reading order is section-3.
        // The simulator can lose the modifier of a synthesized key press, most
        // often the first after launch. A lost press changes nothing, so press
        // again until the selection has moved.
        let nextSelected = app.descendants(matching: .any)[
            "canvas-section-section-3"].images["Selected"]
        for _ in 0..<3 where !nextSelected.exists {
            app.typeKey("]", modifierFlags: .command)
            _ = nextSelected.waitForExistence(timeout: 2)
        }
        XCTAssertTrue(nextSelected.exists)
        app.typeKey(.rightArrow, modifierFlags: .shift)
        XCTAssertTrue(app.staticTexts["Saved · Revision 2"].waitForExistence(timeout: 8))
        let saved = try await latestCanvasItem(id: "section-3")
        XCTAssertEqual(saved.x, 444)
        XCTAssertEqual(saved.y, 24)
        let unchanged = try await latestCanvasItem()
        XCTAssertEqual(unchanged.x, 24)
        XCTAssertEqual(unchanged.y, 24)
    }

    @MainActor
    func testCanvasMoveAndNoteControlsHave44PointTargets() throws {
        let app = try launchIPadCanvas()
        for label in ["Move left", "Move up", "Move down", "Move right", "Add note"] {
            let controls = app.buttons.matching(NSPredicate(format: "label == %@", label))
            XCTAssertGreaterThan(controls.count, 0, label)
            for control in controls.allElementsBoundByIndex {
                XCTAssertGreaterThanOrEqual(control.frame.width, 44, label)
                XCTAssertGreaterThanOrEqual(control.frame.height, 44, label)
            }
        }
    }

    @MainActor
    private func launchIPadCanvas() throws -> XCUIApplication {
        try XCTSkipUnless(UIDevice.current.userInterfaceIdiom == .pad, "Requires iPad simulator")
        let app = XCUIApplication()
        app.launchArguments = [
            "-agentos-token", "proof-token",
            "-agentos.baseURL", "http://127.0.0.1:8767",
            "-agentos-tab", "work",
            "-agentos-work", "idea-I-WORK-1",
            "-agentos-work-canvas", "1",
        ]
        app.launch()
        XCTAssertTrue(app.navigationBars["Canvas"].waitForExistence(timeout: 12))
        XCTAssertTrue(app.descendants(matching: .any)[
            "canvas-section-section-2"].waitForExistence(timeout: 5))
        return app
    }

    @MainActor
    private func button(
        _ app: XCUIApplication, labeled label: String
    ) -> XCUIElement {
        app.buttons.matching(NSPredicate(format: "label == %@", label)).firstMatch
    }

    private func latestCanvasItem(id: String = "section-2") async throws -> (x: Int, y: Int, note: String?) {
        let url = try XCTUnwrap(URL(
            string: "http://127.0.0.1:8767/api/v1/proof-state"))
        let (data, response) = try await URLSession.shared.data(from: url)
        XCTAssertEqual((response as? HTTPURLResponse)?.statusCode, 200)
        let proof = try XCTUnwrap(
            JSONSerialization.jsonObject(with: data) as? [String: Any])
        let requests = try XCTUnwrap(proof["requests"] as? [[String: Any]])
        let revision = try XCTUnwrap(requests.last {
            $0["operation"] as? String == "revise"
        })
        let canvas = try XCTUnwrap(revision["canvas"] as? [String: Any])
        let items = try XCTUnwrap(canvas["items"] as? [[String: Any]])
        let item = try XCTUnwrap(items.first {
            $0["id"] as? String == id
        })
        return (
            try XCTUnwrap(item["x"] as? Int),
            try XCTUnwrap(item["y"] as? Int),
            item["note"] as? String)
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
