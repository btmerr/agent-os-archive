import XCTest

/// Run against `verify_work_browser.py --serve-only --backlog empty`.
final class RemainingNativeInteractionsUITests: XCTestCase {
    private let ideaText = "Make the remaining native controls directly testable"
    private let proofDirectory = URL(
        fileURLWithPath: "/tmp/agentos-native-interaction-ui-proof",
        isDirectory: true)

    override func setUpWithError() throws {
        continueAfterFailure = false
        try FileManager.default.createDirectory(
            at: proofDirectory,
            withIntermediateDirectories: true)
    }

    @MainActor
    func testSettingsSaveStateTracksDraftWithoutExpiring() async throws {
        let app = launchApp([
            "-agentos-tab", "work",
            "-agentos-operator", "settings",
        ])

        XCTAssertTrue(app.navigationBars["Settings"].waitForExistence(timeout: 12))
        let saved = app.staticTexts["Saved"]
        scrollTo(saved, in: app)
        XCTAssertTrue(app.buttons["Test Connection"].isEnabled)
        try capture("00-settings-stable-save-accessibility")

        let address = app.textFields.firstMatch
        XCTAssertTrue(address.waitForExistence(timeout: 3))
        address.tap()
        address.typeText("/")

        let save = app.buttons["Save"]
        scrollTo(save, in: app)
        XCTAssertTrue(save.isEnabled)
        save.tap()

        XCTAssertTrue(saved.waitForExistence(timeout: 5))
        try await Task.sleep(for: .seconds(3))
        XCTAssertTrue(saved.exists)
        XCTAssertTrue(app.buttons["Test Connection"].isEnabled)
    }

    @MainActor
    func testAccessibilityProjectFocusDoesNotCollapseIntoToolbarOverflow() throws {
        let project = "ANOTHER-REPOSITORY"
        let app = launchApp([
            "-agentos.projectFocus", "/repos/\(project)",
            "-agentos-tab", "work",
            "-agentos-operator", "operations",
        ])

        let navigation = app.navigationBars["Operations"]
        XCTAssertTrue(navigation.waitForExistence(timeout: 12))
        let projectFocus = app.buttons["Project focus, \(project)"]
        XCTAssertTrue(projectFocus.waitForExistence(timeout: 5))
        XCTAssertTrue(projectFocus.isHittable)
        XCTAssertGreaterThan(projectFocus.frame.minY, navigation.frame.maxY)
        XCTAssertTrue(app.buttons["Settings"].isHittable)
        XCTAssertFalse(app.buttons["More"].exists)
        try capture("00-operations-project-focus-accessibility")

        projectFocus.tap()
        let allProjects = app.buttons["All projects"]
        XCTAssertTrue(allProjects.waitForExistence(timeout: 5))
        allProjects.tap()
        XCTAssertTrue(app.buttons[
            "Project focus, All projects"
        ].waitForExistence(timeout: 5))

        app.buttons["Settings"].tap()
        XCTAssertTrue(app.navigationBars["Settings"].waitForExistence(timeout: 5))
    }

    @MainActor
    func testHistoryMissionOpensInsideOperatorNavigation() throws {
        let app = launchApp([
            "-agentos-tab", "work",
            "-agentos-operator", "history",
        ])

        let mission = app.buttons.matching(NSPredicate(
            format: "label CONTAINS %@", "Make Settings easier to scan"
        )).firstMatch
        XCTAssertTrue(mission.waitForExistence(timeout: 12))
        XCTAssertTrue(mission.isHittable)
        mission.tap()
        let navigation = app.navigationBars["Mission"]
        XCTAssertTrue(navigation.waitForExistence(timeout: 5))
        try capture("00-history-mission-navigation")

        let back = navigation.buttons.firstMatch
        XCTAssertTrue(back.waitForExistence(timeout: 3))
        XCTAssertTrue(back.isHittable)
        back.tap()
        XCTAssertTrue(app.navigationBars["History"].waitForExistence(timeout: 5))
    }

    @MainActor
    func testMissionDetailTimelineReflowsAtAccessibilitySize() throws {
        let app = launchApp([
            "-agentos-tab", "work",
            "-agentos-operator", "history",
        ])

        let mission = app.buttons.matching(NSPredicate(
            format: "label CONTAINS %@", "Make Settings easier to scan"
        )).firstMatch
        XCTAssertTrue(mission.waitForExistence(timeout: 12))
        mission.tap()
        XCTAssertTrue(app.navigationBars["Mission"].waitForExistence(timeout: 5))

        let event = app.staticTexts["verification.completed"]
        for _ in 0..<16 where !event.isHittable {
            app.swipeUp()
        }
        XCTAssertTrue(event.isHittable)
        let summary = app.staticTexts[
            "The focused accessibility checks passed without changing the reviewed result."
        ]
        XCTAssertTrue(summary.waitForExistence(timeout: 3))
        for _ in 0..<4 where !summary.isHittable {
            app.swipeUp()
        }
        XCTAssertTrue(summary.isHittable)
        try capture("01-mission-timeline-accessibility")
    }

    @MainActor
    func testSettingsResetUsesServerDefaultAndRemovesResetAction() async throws {
        let app = launchApp([
            "-agentos-tab", "work",
            "-agentos-operator", "settings",
            "-agentos-settings", "automation",
        ])

        XCTAssertTrue(app.navigationBars["Settings"].waitForExistence(timeout: 12))
        let workflow = app.buttons["Workflow"]
        XCTAssertTrue(workflow.waitForExistence(timeout: 5))
        XCTAssertEqual(workflow.value as? String, "Fast")
        let reset = app.buttons["Reset to Default"]
        XCTAssertTrue(reset.waitForExistence(timeout: 3))
        try capture("01-settings-modified")

        reset.tap()
        XCTAssertTrue(app.staticTexts["Workflow saved"].waitForExistence(timeout: 5))
        XCTAssertEqual(workflow.value as? String, "Guarded")
        XCTAssertTrue(reset.waitForNonExistence(timeout: 5))
        try capture("02-settings-reset")

        let proof = try await json(at: "/api/v1/proof-state")
        let requests = try XCTUnwrap(proof["requests"] as? [[String: Any]])
        let update = try XCTUnwrap(requests.last {
            $0["operation"] as? String == "update_policy"
        })
        XCTAssertEqual(update["key"] as? String, "workflow.mode")
        XCTAssertEqual(update["value"] as? String, "guarded")
        XCTAssertEqual(update["modified"] as? Bool, false)
    }

    @MainActor
    func testNewIdeaCreationAndLongFormScrolling() async throws {
        let scrollApp = launchApp([
            "-agentos-tab", "work",
            "-agentos-operator", "backlog",
            "-agentos-new-idea", "1",
        ])

        let navigation = scrollApp.navigationBars["New Idea"]
        XCTAssertTrue(navigation.waitForExistence(timeout: 12))
        let add = navigation.buttons["Add"]
        XCTAssertFalse(add.isEnabled)

        let description = ideaField(in: scrollApp)
        XCTAssertTrue(description.waitForExistence(timeout: 3))
        description.tap()
        description.typeText(ideaText)
        XCTAssertTrue(add.isEnabled)
        if scrollApp.keyboards.firstMatch.exists {
            scrollApp.swipeDown()
            XCTAssertTrue(
                scrollApp.keyboards.firstMatch.waitForNonExistence(timeout: 3))
        }

        let planning = scrollApp.buttons["Planning options"]
        scrollTo(planning, in: scrollApp)
        planning.tap()
        let startPlanning = scrollApp.buttons["Add and Start Planning"]
        scrollTo(startPlanning, in: scrollApp)
        XCTAssertTrue(startPlanning.isHittable)
        try capture("03-new-idea-scrolled")
        navigation.buttons["Cancel"].tap()
        XCTAssertTrue(navigation.waitForNonExistence(timeout: 5))
        scrollApp.terminate()

        let app = launchApp([
            "-agentos-tab", "work",
            "-agentos-operator", "backlog",
            "-agentos-new-idea", "1",
        ])
        let createNavigation = app.navigationBars["New Idea"]
        XCTAssertTrue(createNavigation.waitForExistence(timeout: 12))
        let createDescription = ideaField(in: app)
        XCTAssertTrue(createDescription.waitForExistence(timeout: 3))
        createDescription.tap()
        createDescription.typeText(ideaText)
        if app.keyboards.firstMatch.exists {
            app.swipeDown()
            XCTAssertTrue(app.keyboards.firstMatch.waitForNonExistence(timeout: 3))
        }

        let submit = createNavigation.buttons["Add"]
        XCTAssertTrue(submit.isEnabled && submit.isHittable)
        submit.tap()
        XCTAssertTrue(createNavigation.waitForNonExistence(timeout: 8))
        XCTAssertTrue(app.buttons.matching(NSPredicate(
            format: "label CONTAINS %@", ideaText
        )).firstMatch.waitForExistence(timeout: 5))
        try capture("04-new-idea-created")

        let proof = try await json(at: "/api/v1/proof-state")
        let requests = try XCTUnwrap(proof["requests"] as? [[String: Any]])
        let request = try XCTUnwrap(requests.last {
            $0["operation"] as? String == "queue_idea"
        })
        XCTAssertEqual(request["text"] as? String, ideaText)
        XCTAssertEqual(request["repository_root"] as? String, "/repos/ANOTHER-REPOSITORY")
        XCTAssertEqual(request["tags"] as? [String], [])
        let created = try XCTUnwrap(proof["created_idea"] as? [String: Any])
        XCTAssertEqual(created["id"] as? String, "I-BACKLOG-CREATED")
    }

    @MainActor
    func testWorkAndBuildPaginationAppendOlderRows() throws {
        let workApp = launchApp([
            "-agentos-tab", "work",
            "-agentos-work", "list",
        ])
        let olderWork = workApp.buttons["Load older Work"]
        XCTAssertTrue(olderWork.waitForExistence(timeout: 12))
        olderWork.tap()
        XCTAssertTrue(workApp.staticTexts[
            "Keep recovery actions reversible"
        ].waitForExistence(timeout: 8))
        XCTAssertFalse(workApp.buttons["Load older Work"].exists)
        try capture("05-work-pagination")
        workApp.terminate()

        let buildsApp = launchApp([
            "-agentos-tab", "builds",
            "-agentos-build", "list",
        ])
        let olderBuilds = buildsApp.buttons["Load older Builds"]
        XCTAssertTrue(olderBuilds.waitForExistence(timeout: 12))
        olderBuilds.tap()
        XCTAssertTrue(buildsApp.staticTexts[
            "Verify the earlier recovery flow"
        ].waitForExistence(timeout: 8))
        XCTAssertFalse(buildsApp.buttons["Load older Builds"].exists)
        try capture("06-build-pagination")
    }

    @MainActor
    func testIntentTraceAtAccessibilitySize() throws {
        let app = launchApp([
            "-agentos-tab", "builds",
            "-agentos-build", "M-WORK-1",
            "-agentos-intent-trace", "1",
            "-UIPreferredContentSizeCategoryName",
            "UICTContentSizeCategoryAccessibilityXXL",
        ])

        XCTAssertTrue(app.navigationBars["Intent trace"].waitForExistence(timeout: 12))
        XCTAssertTrue(app.descendants(matching: .any).matching(NSPredicate(
            format: "label CONTAINS %@",
            "Ship the Work product from the exact approved revision."
        )).firstMatch.waitForExistence(timeout: 5))
        try capture("20-intent-trace-accessibility-interpretation")

        let affected = app.buttons["Affected files"]
        scrollTo(affected, in: app)
        affected.tap()
        XCTAssertTrue(app.staticTexts["agentos/web/work.js"].waitForExistence(timeout: 3))
        let verification = app.descendants(matching: .any).matching(NSPredicate(
            format: "label BEGINSWITH %@", "Verification"
        )).firstMatch
        scrollTo(verification, in: app)
        try capture("21-intent-trace-accessibility-criterion")

        let missing = app.buttons["Missing links"]
        scrollTo(missing, in: app)
        missing.tap()
        XCTAssertTrue(app.staticTexts[
            "Criterion-Specific Evidence"
        ].waitForExistence(timeout: 3))
        let traceGap = app.staticTexts[
            "Criterion-Specific Outcome Coverage"
        ]
        scrollTo(traceGap, in: app)
        try capture("22-intent-trace-accessibility-gaps")
    }

    @MainActor
    func testIntentTraceKeepsCompactRowsAtStandardSize() throws {
        let app = launchApp([
            "-agentos-tab", "builds",
            "-agentos-build", "M-WORK-1",
            "-agentos-intent-trace", "1",
        ])

        XCTAssertTrue(app.navigationBars["Intent trace"].waitForExistence(timeout: 12))
        XCTAssertTrue(app.descendants(matching: .any).matching(NSPredicate(
            format: "label CONTAINS %@",
            "Ship the Work product from the exact approved revision."
        )).firstMatch.waitForExistence(timeout: 5))

        let affected = app.buttons["Affected files"]
        scrollTo(affected, in: app)
        affected.tap()
        XCTAssertTrue(app.staticTexts["agentos/web/work.js"].waitForExistence(timeout: 3))

        let missing = app.buttons["Missing links"]
        scrollTo(missing, in: app)
        missing.tap()
        XCTAssertTrue(app.staticTexts[
            "Criterion-Specific Evidence"
        ].waitForExistence(timeout: 3))
    }

    @MainActor
    func testLibrarySourceLinksOpenCanonicalWorkAndBuild() throws {
        let app = launchApp([
            "-agentos-tab", "library",
            "-agentos-library", "EV-VISUAL-PROOF-1",
        ])

        XCTAssertTrue(app.navigationBars["Visual"].waitForExistence(timeout: 12))
        let sourceWork = app.buttons.matching(NSPredicate(
            format: "label CONTAINS %@", "Research/backfill quality mode"
        )).firstMatch
        XCTAssertTrue(sourceWork.waitForExistence(timeout: 5))
        sourceWork.tap()
        XCTAssertTrue(app.navigationBars["Work"].waitForExistence(timeout: 8))
        XCTAssertTrue(app.staticTexts[
            "Research/backfill quality mode"
        ].waitForExistence(timeout: 5))
        try capture("07-library-source-work")

        app.navigationBars["Work"].buttons.firstMatch.tap()
        XCTAssertTrue(app.navigationBars["Visual"].waitForExistence(timeout: 5))
        let sourceBuild = app.buttons.matching(NSPredicate(
            format: "label CONTAINS %@", "Ship the Work product"
        )).firstMatch
        XCTAssertTrue(sourceBuild.waitForExistence(timeout: 5))
        sourceBuild.tap()
        XCTAssertTrue(app.navigationBars["Build"].waitForExistence(timeout: 8))
        XCTAssertTrue(app.staticTexts["Ship the Work product"].exists)
        try capture("08-library-source-build")
    }

    @MainActor
    func testLibraryVisualDetailAtAccessibilitySize() throws {
        let app = launchApp([
            "-agentos-tab", "library",
            "-agentos-library", "EV-VISUAL-PROOF-1",
            "-UIPreferredContentSizeCategoryName",
            "UICTContentSizeCategoryAccessibilityXXL",
        ])

        XCTAssertTrue(app.navigationBars["Visual"].waitForExistence(timeout: 12))
        XCTAssertTrue(app.staticTexts[
            "Calm work review direction"
        ].waitForExistence(timeout: 5))
        try capture("13-library-visual-accessibility-top")

        let sourceWork = app.buttons.matching(NSPredicate(
            format: "label CONTAINS %@", "Research/backfill quality mode"
        )).firstMatch
        scrollTo(sourceWork, in: app)
        XCTAssertTrue(sourceWork.isHittable)
        let sourceBuild = app.buttons.matching(NSPredicate(
            format: "label CONTAINS %@", "Ship the Work product"
        )).firstMatch
        XCTAssertTrue(sourceBuild.waitForExistence(timeout: 3))
        try capture("14-library-visual-accessibility-sources")

        sourceWork.tap()
        XCTAssertTrue(app.navigationBars["Work"].waitForExistence(timeout: 8))
        XCTAssertTrue(app.staticTexts[
            "Research/backfill quality mode"
        ].waitForExistence(timeout: 5))
        app.navigationBars["Work"].buttons.firstMatch.tap()
        XCTAssertTrue(app.navigationBars["Visual"].waitForExistence(timeout: 5))

        let deployed = app.descendants(matching: .any).matching(NSPredicate(
            format: "label == %@", "Deployed, Not reached"
        )).firstMatch
        scrollTo(deployed, in: app)
        let merged = app.descendants(matching: .any).matching(NSPredicate(
            format: "label == %@", "Merged, Reached"
        )).firstMatch
        XCTAssertTrue(merged.waitForExistence(timeout: 3))
        try capture("15-library-visual-accessibility-proof")
    }

    @MainActor
    func testLibraryKnowledgeDetailAtAccessibilitySize() throws {
        let app = launchApp([
            "-agentos-tab", "library",
            "-agentos-library", "K-PROOF-1",
            "-UIPreferredContentSizeCategoryName",
            "UICTContentSizeCategoryAccessibilityXXL",
        ])

        XCTAssertTrue(app.navigationBars["Knowledge"].waitForExistence(timeout: 12))
        XCTAssertTrue(app.staticTexts[
            "Deploys need a green release gate"
        ].waitForExistence(timeout: 5))
        try capture("16-library-knowledge-accessibility-top")

        let sourceBuild = app.buttons.matching(NSPredicate(
            format: "label CONTAINS %@", "View source Build"
        )).firstMatch
        scrollTo(sourceBuild, in: app)
        XCTAssertTrue(sourceBuild.isHittable)
        try capture("17-library-knowledge-accessibility-source")

        sourceBuild.tap()
        XCTAssertTrue(app.navigationBars["Build"].waitForExistence(timeout: 8))
        XCTAssertTrue(app.staticTexts["Ship the Work product"].waitForExistence(timeout: 5))
        app.navigationBars["Build"].buttons.firstMatch.tap()
        XCTAssertTrue(app.navigationBars["Knowledge"].waitForExistence(timeout: 5))

        let technical = app.buttons["Technical provenance"]
        scrollTo(technical, in: app)
        technical.tap()
        let sourceRecord = app.descendants(matching: .any).matching(NSPredicate(
            format: "label CONTAINS %@", "E-KNOWLEDGE-PROOF-1"
        )).firstMatch
        XCTAssertTrue(sourceRecord.waitForExistence(timeout: 3))
        try capture("18-library-knowledge-accessibility-technical")

        let original = app.buttons["Original record"]
        scrollTo(original, in: app)
        original.tap()
        let originalRecord = app.descendants(matching: .any).matching(NSPredicate(
            format: "label CONTAINS %@", "01KYWZ4SGE93RNY1RJ7QXW7AD5"
        )).firstMatch
        XCTAssertTrue(originalRecord.waitForExistence(timeout: 3))
        try capture("19-library-knowledge-accessibility-original")
    }

    @MainActor
    func testLibraryKnowledgeKeepsCompactProvenanceAtStandardSize() throws {
        let app = launchApp([
            "-agentos-tab", "library",
            "-agentos-library", "K-PROOF-1",
        ])

        XCTAssertTrue(app.navigationBars["Knowledge"].waitForExistence(timeout: 12))
        let sourceBuild = app.buttons.matching(NSPredicate(
            format: "label CONTAINS %@", "View source Build"
        )).firstMatch
        scrollTo(sourceBuild, in: app)
        sourceBuild.tap()
        XCTAssertTrue(app.navigationBars["Build"].waitForExistence(timeout: 8))
        XCTAssertTrue(app.staticTexts["Ship the Work product"].waitForExistence(timeout: 5))
        app.navigationBars["Build"].buttons.firstMatch.tap()
        XCTAssertTrue(app.navigationBars["Knowledge"].waitForExistence(timeout: 5))

        let technical = app.buttons["Technical provenance"]
        scrollTo(technical, in: app)
        technical.tap()
        let sourceRecord = app.descendants(matching: .any).matching(NSPredicate(
            format: "label CONTAINS %@", "E-KNOWLEDGE-PROOF-1"
        )).firstMatch
        XCTAssertTrue(sourceRecord.waitForExistence(timeout: 3))

        let original = app.buttons["Original record"]
        scrollTo(original, in: app)
        original.tap()
        let originalRecord = app.descendants(matching: .any).matching(NSPredicate(
            format: "label CONTAINS %@", "01KYWZ4SGE93RNY1RJ7QXW7AD5"
        )).firstMatch
        XCTAssertTrue(originalRecord.waitForExistence(timeout: 3))
    }

    @MainActor
    func testBrainReviewDecisionStaysInsideOperatorNavigation() throws {
        let app = launchApp([
            "-agentos-tab", "work",
            "-agentos-operator", "brain",
        ])

        XCTAssertTrue(app.navigationBars["Brain"].waitForExistence(timeout: 12))
        XCTAssertTrue(app.buttons["Assistant"].waitForExistence(timeout: 5))
        XCTAssertTrue(app.staticTexts[
            "One assigned Build needs your approval."
        ].waitForExistence(timeout: 5))
        try capture("09-brain-assistant")

        app.segmentedControls.buttons["Operator"].tap()
        XCTAssertTrue(app.staticTexts[
            "Current assignment"
        ].waitForExistence(timeout: 5))
        let review = app.buttons.matching(NSPredicate(
            format: "label CONTAINS %@", "Review approval"
        )).firstMatch
        XCTAssertTrue(review.waitForExistence(timeout: 5))
        XCTAssertTrue(review.isHittable)
        try capture("09-brain-operator")
        review.tap()

        XCTAssertTrue(app.navigationBars["Operations"].waitForExistence(timeout: 8))
        XCTAssertFalse(app.navigationBars["Brain"].exists)
        XCTAssertTrue(app.staticTexts[
            "Approve this exact specification?"
        ].waitForExistence(timeout: 5))
        XCTAssertTrue(app.buttons["Approve"].exists)
        try capture("10-brain-review-routed")
    }

    @MainActor
    func testBrainDashboardKeepsGoalActionsSecondary() throws {
        let app = launchApp([
            "-agentos-tab", "work",
            "-agentos-operator", "brain",
        ])

        XCTAssertTrue(app.navigationBars["Brain"].waitForExistence(timeout: 12))
        app.segmentedControls.buttons["Operator"].tap()
        XCTAssertTrue(app.staticTexts["Current assignment"].waitForExistence(timeout: 5))
        let actions = app.buttons["Assignment actions"]
        XCTAssertTrue(actions.waitForExistence(timeout: 5))
        actions.tap()
        XCTAssertTrue(app.buttons["Complete assignment"].waitForExistence(timeout: 5))
        try capture("11-brain-assignment-actions")
    }

    @MainActor
    func testWorkHandoffStartsPlanningFromExactRevision() async throws {
        let app = launchApp([
            "-agentos-tab", "work",
            "-agentos-work", "idea-I-WORK-1",
        ])

        XCTAssertTrue(app.navigationBars["Work"].waitForExistence(timeout: 12))
        try capture("12-work-document")
        let handle = app.buttons["Handle it"]
        scrollTo(handle, in: app)
        app.swipeUp()
        XCTAssertTrue(handle.waitForExistence(timeout: 3))
        XCTAssertTrue(handle.isHittable)
        try capture("12-work-handoff")

        handle.tap()
        let start = app.buttons["Start planning"]
        XCTAssertTrue(start.waitForExistence(timeout: 5))
        XCTAssertTrue(app.staticTexts.matching(NSPredicate(
            format: "label CONTAINS %@", "Revision 1 in ANOTHER-REPOSITORY"
        )).firstMatch.exists)
        start.tap()

        XCTAssertTrue(app.staticTexts["Getting ready"].waitForExistence(timeout: 8))
        XCTAssertTrue(app.staticTexts.matching(NSPredicate(
            format: "label CONTAINS %@", "No action is repeated automatically"
        )).firstMatch.exists)
        XCTAssertFalse(app.buttons["Handle it"].exists)

        let proof = try await json(at: "/api/v1/proof-state")
        let requests = try XCTUnwrap(proof["requests"] as? [[String: Any]])
        let handoff = try XCTUnwrap(requests.last {
            $0["operation"] as? String == "handle"
        })
        XCTAssertEqual(handoff["provided_digest"] as? String, "digest-work-1")
        XCTAssertEqual(handoff["expected_digest"] as? String, "digest-work-1")
    }

    @MainActor
    func testWorkHandoffRemainsReachableAtAccessibilitySize() throws {
        let app = launchApp([
            "-agentos-tab", "work",
            "-agentos-work", "idea-I-WORK-1",
            "-UIPreferredContentSizeCategoryName",
            "UICTContentSizeCategoryAccessibilityXXL",
        ])

        XCTAssertTrue(app.navigationBars["Work"].waitForExistence(timeout: 12))
        try capture("23-work-accessibility-text")

        let handle = app.buttons["Handle it"]
        scrollTo(handle, in: app)
        app.swipeUp()
        XCTAssertTrue(handle.waitForExistence(timeout: 3))
        XCTAssertTrue(handle.isHittable)
        XCTAssertTrue(app.buttons["Keep working"].exists)
        try capture("24-work-handoff-accessibility")
    }

    @MainActor
    func testWorkAttentionCardRendersPayloadAndControlRoutesToBuild() throws {
        let app = launchApp([
            "-agentos-tab", "work",
            "-agentos-work-attention", "1",
        ])

        XCTAssertTrue(app.navigationBars["Work"].waitForExistence(timeout: 12))
        let card = app.descendants(matching: .any)
            .matching(identifier: "work-attention-card").firstMatch
        scrollTo(card, in: app)
        XCTAssertTrue(card.waitForExistence(timeout: 5))

        // Accessibility assertion: VoiceOver receives the payload-derived
        // context (Action/Reason/If you do nothing/Recommendation/Affected
        // goal), not re-created client copy.
        XCTAssertTrue(card.label.contains("Needs you"))
        XCTAssertTrue(card.label.contains("Review the decision"))
        XCTAssertTrue(card.label.contains(
            "Reason: The reviewed change is ready for your decision."))
        XCTAssertTrue(card.label.contains(
            "If you do nothing: Work on the affected goal remains blocked until it is resolved."))
        XCTAssertTrue(card.label.contains(
            "Recommendation: Review the evidence and choose."))
        XCTAssertTrue(card.label.contains("Affected goal:"))
        try capture("25-work-attention-card")

        // Control-to-Build routing: tapping a legal control opens the exact
        // current Build, never a direct approve/answer/resume effect from
        // the card itself.
        let review = app.buttons["Review"]
        XCTAssertTrue(review.waitForExistence(timeout: 5))
        XCTAssertTrue(review.isHittable)
        review.tap()

        XCTAssertTrue(app.navigationBars["Build"].waitForExistence(timeout: 8))
        XCTAssertTrue(app.staticTexts.matching(NSPredicate(
            format: "label CONTAINS %@", "Ship the Work product"
        )).firstMatch.waitForExistence(timeout: 5))
        try capture("26-work-attention-routed-to-build")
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

    @MainActor
    private func ideaField(in app: XCUIApplication) -> XCUIElement {
        let textField = app.textFields["Idea description"]
        return textField.exists ? textField : app.textViews["Idea description"]
    }

    @MainActor
    private func scrollTo(_ element: XCUIElement, in app: XCUIApplication) {
        for _ in 0..<6 where !element.isHittable {
            app.swipeUp()
        }
        XCTAssertTrue(element.waitForExistence(timeout: 3))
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
