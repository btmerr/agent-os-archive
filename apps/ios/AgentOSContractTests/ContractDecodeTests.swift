import XCTest

private final class ContractURLProtocol: URLProtocol {
    nonisolated(unsafe) static var handler: (@Sendable (URLRequest) throws -> (
        HTTPURLResponse, Data
    ))?
    nonisolated(unsafe) static var requestedPaths: [String] = []

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        guard let handler = Self.handler else {
            client?.urlProtocol(self, didFailWithError: URLError(.badServerResponse))
            return
        }
        do {
            let (response, data) = try handler(request)
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: data)
            client?.urlProtocolDidFinishLoading(self)
        } catch {
            client?.urlProtocol(self, didFailWithError: error)
        }
    }

    override func stopLoading() {}
}

/// Plain top-level function, not a `self`/`Self` member access, so it can be
/// called from inside a detached, non-MainActor `Task` closure without
/// carrying anything isolated across the boundary.
private func makeSnakeCaseDecoder() -> JSONDecoder {
    let decoder = JSONDecoder()
    decoder.keyDecodingStrategy = .convertFromSnakeCase
    return decoder
}

/// Real Codable contract proof for the payloads native clients decode.
/// Fixtures are captured, versioned JSON from the live server projections
/// (`tools/verify_ios_contract.py --regenerate-fixtures`); the shape-broken
/// variants each drop the one required, non-optional, non-lossy field so a
/// break surfaces as a typed `DecodingError`, never a crash or a silent pass.
final class ContractDecodeTests: XCTestCase {
    private let workPageJSON = """
    {
      "work": [{
        "work_id": "idea-W-1", "title": "Ship Product contracts",
        "repository": {"root": "/repos/widget", "slug": "acme/widget"},
        "status": "note", "status_label": "Note", "related_builds": []
      }],
      "pagination": {"limit": 25, "returned": 1, "total": 1,
                     "truncated": false}
    }
    """

    private let workDetailJSON = """
    {
      "work_id": "idea-W-1", "title": "Ship Product contracts",
      "repository": {"root": "/repos/widget", "slug": "acme/widget"},
      "status": "note", "status_label": "Note", "related_builds": [],
      "revision": {"id": "R-1", "digest": "sha256:revision", "number": 1},
      "content": {"format": "work.note.v1", "sections": [],
                  "draft_question": "", "canvas": {"view": "canvas", "items": [
                    {"id": "section-0", "x": 24, "y": 24,
                     "note": "Check the iPad layout."},
                    {"id": "section-1", "x": 344, "y": 24}
                  ]},
                  "constraints": [], "accepted_suggestions": [], "references": []},
      "handoff": {"eligible": true,
                  "revision": {"id": "R-1", "digest": "sha256:revision", "number": 1},
                  "repository": {"root": "/repos/widget", "slug": "acme/widget"}}
    }
    """

    private let buildPageJSON = """
    {
      "builds": [{"id": "M-1", "title": "Build Product contracts",
                  "repository": {"root": "/repos/widget", "slug": "acme/widget"},
                  "state": "building", "state_detail": "The Build is running.",
                  "needs_you": false}],
      "pagination": {"limit": 25, "returned": 1, "total": 1,
                     "truncated": false}
    }
    """

    private let buildDetailJSON = """
    {
      "id": "M-1", "title": "Build Product contracts",
      "repository": {"root": "/repos/widget", "slug": "acme/widget"},
      "state": "building", "state_detail": "The Build is running.",
      "needs_you": false, "chronology": [], "proof_spine": []
    }
    """

    private let libraryPageJSON = """
    {
      "knowledge": [{"id": "memory-1", "statement": "Keep one authority",
                     "detail": "Product models are shared.", "category": "Knowledge",
                     "repository": {"root": "/repos/widget", "slug": "acme/widget"},
                     "tags": ["ios"]}],
      "visuals": [{"id": "visual-1", "title": "Contract proof",
                   "description": "A seeded accepted visual.",
                   "proof": {"reached": ["Verified"], "levels": [
                     {"key": "verified", "label": "Verified", "status": "confirmed"}
                   ]}}],
      "pagination": {"limit": 25, "returned": 1, "truncated": false}
    }
    """

    private func fixtureData(_ name: String) throws -> Data {
        let bundle = Bundle(for: Self.self)
        let url = try XCTUnwrap(
            bundle.url(forResource: name, withExtension: "json"),
            "missing fixture \(name).json")
        return try Data(contentsOf: url)
    }

    private func assertKeyNotFound(
        _ error: Error, expectedKey: String, file: StaticString = #filePath,
        line: UInt = #line
    ) {
        guard let decodingError = error as? DecodingError else {
            XCTFail("expected a DecodingError, got \(error)", file: file, line: line)
            return
        }
        guard case .keyNotFound(let key, _) = decodingError else {
            XCTFail("expected .keyNotFound, got \(decodingError)", file: file, line: line)
            return
        }
        XCTAssertEqual(key.stringValue, expectedKey, file: file, line: line)
    }

    // MARK: - Build review threads and saved web drafts

    private struct ReviewFixture: Codable, Equatable {
        var comments: [BuildReviewComment]
        var listing: BuildReviewThreads
        var savedDraft: BuildReviewDraft
        var drafts: BuildReviewDrafts
    }

    func testReviewThreadsAndSavedWebDraftPreserveExactAnchors() throws {
        let data = try fixtureData("review_threads")
        let fixture = try makeSnakeCaseDecoder().decode(ReviewFixture.self, from: data)
        XCTAssertEqual(fixture.listing.threads.map(\.state),
                       ["open", "outdated", "addressed", "resolved"])
        for (comment, thread) in zip(fixture.comments, fixture.listing.threads) {
            XCTAssertEqual(comment.repository, "acme/app")
            XCTAssertEqual(comment.path, "app.py")
            XCTAssertEqual(thread.path, comment.path)
            XCTAssertEqual(thread.start, comment.start)
            XCTAssertEqual(thread.end, comment.end)
            XCTAssertEqual(thread.anchor, comment.anchor)
            XCTAssertEqual(thread.head, comment.head)
            XCTAssertEqual(thread.commentedOn, comment.head)
            XCTAssertEqual(thread.checkedAtHead, fixture.listing.head)
            XCTAssertEqual(thread.checksStatus, "fresh")
            XCTAssertEqual(thread.checks.count, 1)
        }
        XCTAssertNotEqual(fixture.comments[0].head, fixture.listing.head)
        XCTAssertNotNil(fixture.listing.threads[1].edit)
        XCTAssertEqual(fixture.savedDraft, fixture.drafts.drafts.single)
        XCTAssertEqual(fixture.savedDraft.repository, "acme/app")
        XCTAssertEqual(fixture.savedDraft.base, fixture.comments[0].base)
        XCTAssertEqual(fixture.savedDraft.head, fixture.drafts.head)
        XCTAssertEqual(fixture.savedDraft.path, "app.py")
        XCTAssertEqual(fixture.savedDraft.start, 4)
        XCTAssertEqual(fixture.savedDraft.end, 5)
        XCTAssertEqual(fixture.savedDraft.body, "Saved on web")
        XCTAssertEqual(fixture.savedDraft.author, "reviewer@example.com")
        let encoder = JSONEncoder()
        encoder.keyEncodingStrategy = .convertToSnakeCase
        XCTAssertEqual(try makeSnakeCaseDecoder().decode(
            ReviewFixture.self, from: encoder.encode(fixture)), fixture)
    }

    func testMalformedReviewAnchorsFailWithTypedDecodingErrors() throws {
        let fixture = try XCTUnwrap(JSONSerialization.jsonObject(
            with: fixtureData("review_threads")) as? [String: Any])
        let comments = try XCTUnwrap(fixture["comments"] as? [[String: Any]])
        let listing = try XCTUnwrap(fixture["listing"] as? [String: Any])
        let threads = try XCTUnwrap(listing["threads"] as? [[String: Any]])
        let draft = try XCTUnwrap(fixture["saved_draft"] as? [String: Any])
        let cases: [(String, Any)] = [
            ("path", ""), ("path", 7), ("start", 0), ("start", -1),
            ("start", 9), ("start", "4"), ("start", true),
            ("end", 0), ("end", 1.5), ("head", "main"),
            ("head", String(repeating: "g", count: 40)),
            ("repository", ""), ("base", "HEAD"),
            ("anchor", "sha256:replacement"),
            ("anchor", String(repeating: "z", count: 64)),
        ]
        for (index, original) in [comments[0], threads[0], draft].enumerated() {
            func decode(_ row: [String: Any]) throws {
                let data = try JSONSerialization.data(withJSONObject: row)
                let decoder = makeSnakeCaseDecoder()
                switch index {
                case 0: _ = try decoder.decode(BuildReviewComment.self, from: data)
                case 1: _ = try decoder.decode(BuildReviewThread.self, from: data)
                default: _ = try decoder.decode(BuildReviewDraft.self, from: data)
                }
            }
            for (key, value) in cases where original[key] != nil {
                var broken = original
                broken[key] = value
                XCTAssertThrowsError(try decode(broken), "\(index): \(key)=\(value)") {
                    XCTAssertTrue($0 is DecodingError)
                }
            }
            for key in ["path", "start", "end", "head", "repository", "base", "anchor"]
                where original[key] != nil {
                for replacement in [nil, NSNull()] as [Any?] {
                    var broken = original
                    broken[key] = replacement
                    XCTAssertThrowsError(try decode(broken), "\(index): missing/null \(key)") {
                        XCTAssertTrue($0 is DecodingError)
                    }
                }
            }
        }
    }

    // MARK: - Valid fixtures decode through the real models

    func testValidMissionsFixtureDecodesThroughMissionPage() throws {
        let data = try fixtureData("missions_valid")
        let page = try makeSnakeCaseDecoder().decode(MissionPage.self, from: data)
        XCTAssertFalse(page.missions.isEmpty)
        XCTAssertFalse(page.missions[0].missionId.isEmpty)
    }

    func testValidDecisionsFixtureDecodesThroughDecisionArray() throws {
        let data = try fixtureData("decisions_valid")
        let decisions = try makeSnakeCaseDecoder().decode([Decision].self, from: data)
        XCTAssertFalse(decisions.isEmpty)
        XCTAssertFalse(decisions[0].decisionId.isEmpty)
    }

    // MARK: - Shape-broken fixtures fail typed, not crash

    func testShapeBrokenMissionsFixtureFailsWithATypedDecodingError() throws {
        let data = try fixtureData("missions_shape_broken")
        XCTAssertThrowsError(
            try makeSnakeCaseDecoder().decode(MissionPage.self, from: data)
        ) { assertKeyNotFound($0, expectedKey: "missionId") }
    }

    func testShapeBrokenDecisionsFixtureFailsWithATypedDecodingError() throws {
        let data = try fixtureData("decisions_shape_broken")
        XCTAssertThrowsError(
            try makeSnakeCaseDecoder().decode([Decision].self, from: data)
        ) { assertKeyNotFound($0, expectedKey: "decisionId") }
    }

    // MARK: - Sendable / actor-isolation contract holds off the main actor

    func testMissionPageDecodesUnderBackgroundActorIsolation() async throws {
        let data = try fixtureData("missions_valid")
        let missionCount = try await Task.detached {
            try makeSnakeCaseDecoder().decode(MissionPage.self, from: data).missions.count
        }.value
        XCTAssertGreaterThan(missionCount, 0)
    }

    func testDecisionArrayDecodesUnderBackgroundActorIsolation() async throws {
        let data = try fixtureData("decisions_valid")
        let decisionCount = try await Task.detached {
            try makeSnakeCaseDecoder().decode([Decision].self, from: data).count
        }.value
        XCTAssertGreaterThan(decisionCount, 0)
    }

    // MARK: - Product projection fixtures decode through the shared authority

    func testValidProductPageAndDetailFixturesDecode() throws {
        let decoder = makeSnakeCaseDecoder()
        let workPage = try decoder.decode(
            ProductWorkPage.self, from: XCTUnwrap(workPageJSON.data(using: .utf8)))
        let workDetail = try decoder.decode(
            ProductWorkDetail.self, from: XCTUnwrap(workDetailJSON.data(using: .utf8)))
        let buildPage = try decoder.decode(
            ProductBuildPage.self, from: XCTUnwrap(buildPageJSON.data(using: .utf8)))
        let buildDetail = try decoder.decode(
            ProductBuildDetail.self, from: XCTUnwrap(buildDetailJSON.data(using: .utf8)))

        XCTAssertEqual(workPage.work.single?.workId, "idea-W-1")
        XCTAssertEqual(workDetail.revision.number, 1)
        XCTAssertEqual(workDetail.content.canvas.items.count, 2)
        XCTAssertEqual(workDetail.content.canvas.items[0].note, "Check the iPad layout.")
        XCTAssertNil(workDetail.content.canvas.items[1].note)
        XCTAssertEqual(buildPage.builds.single?.id, "M-1")
        XCTAssertEqual(buildDetail.state, "building")
    }

    func testValidLibraryAndVisualFixtureDecodes() throws {
        let page = try makeSnakeCaseDecoder().decode(
            ProductLibraryPage.self,
            from: XCTUnwrap(libraryPageJSON.data(using: .utf8)))
        XCTAssertEqual(page.knowledge.single?.id, "memory-1")
        XCTAssertEqual(page.visuals.single?.id, "visual-1")
        XCTAssertEqual(page.visuals.single?.proof?.levels.single?.key, "verified")
    }

    func testRequiredProductKeyFailureNamesTheWorkContract() throws {
        var fixture = try XCTUnwrap(JSONSerialization.jsonObject(
            with: XCTUnwrap(workPageJSON.data(using: .utf8))) as? [String: Any])
        var work = try XCTUnwrap(fixture["work"] as? [[String: Any]])
        work[0].removeValue(forKey: "title")
        fixture["work"] = work
        let data = try JSONSerialization.data(withJSONObject: fixture)
        XCTAssertThrowsError(
            try makeSnakeCaseDecoder().decode(ProductWorkPage.self, from: data),
            "Product Work fixture must reject a missing required title"
        ) { assertKeyNotFound($0, expectedKey: "title") }
    }

    // MARK: - Namespace-aware transport uses one session and error contract

    func testGetDefaultsToAgentAndSelectsProductNamespace() async throws {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [ContractURLProtocol.self]
        let session = URLSession(configuration: configuration)
        let payload = try XCTUnwrap(workPageJSON.data(using: .utf8))
        ContractURLProtocol.requestedPaths = []
        ContractURLProtocol.handler = { request in
            ContractURLProtocol.requestedPaths.append(request.url?.path ?? "")
            XCTAssertEqual(request.value(forHTTPHeaderField: "Authorization"),
                           "Bearer contract-token")
            let response = try XCTUnwrap(HTTPURLResponse(
                url: XCTUnwrap(request.url), statusCode: 200,
                httpVersion: nil, headerFields: ["Content-Type": "application/json"]))
            return (response, payload)
        }
        defer { ContractURLProtocol.handler = nil }
        let client = APIClient(
            baseURL: try XCTUnwrap(URL(string: "http://fixture.invalid")),
            token: "contract-token", session: session, longPollSession: session)

        let _: ProductWorkPage = try await client.get("work")
        let _: ProductWorkPage = try await client.get("work", namespace: .product)

        XCTAssertEqual(ContractURLProtocol.requestedPaths, [
            "/api/agent/v1/work", "/api/v1/work",
        ])
    }

    func testErrorEnvelopeAndMalformedEnvelopeRemainTyped() async throws {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [ContractURLProtocol.self]
        let session = URLSession(configuration: configuration)
        ContractURLProtocol.handler = { request in
            let malformed = request.url?.lastPathComponent == "malformed"
            let json = malformed
                ? #"{"detail":"missing required error"}"#
                : #"{"error":"work.conflict","detail":"stale revision"}"#
            let response = try XCTUnwrap(HTTPURLResponse(
                url: XCTUnwrap(request.url), statusCode: 409,
                httpVersion: nil, headerFields: ["Content-Type": "application/json"]))
            return (response, Data(json.utf8))
        }
        defer { ContractURLProtocol.handler = nil }
        let client = APIClient(
            baseURL: try XCTUnwrap(URL(string: "http://fixture.invalid")),
            token: "contract-token", session: session, longPollSession: session)

        do {
            let _: ProductWorkPage = try await client.get(
                "valid-error", namespace: .product)
            XCTFail("Product error envelope must throw")
        } catch let error as APIError {
            XCTAssertEqual(error.code, "work.conflict")
            XCTAssertEqual(error.detail, "stale revision")
        }
        do {
            let _: ProductWorkPage = try await client.get(
                "malformed", namespace: .product)
            XCTFail("Malformed Product error envelope must throw")
        } catch let error as APIError {
            XCTAssertEqual(error.code, "invalid_error_envelope")
            XCTAssertEqual(error.httpStatus, 409)
        }
    }

    // MARK: - Answer race settlement (decision.already_answered)

    /// Inline literals: the Agent API's 409 envelope for a Decision another
    /// answer already settled, with and without the settlement's fields.
    private let alreadyAnsweredSettledJSON = """
    {
      "error": "service_conflict",
      "detail": "D-RACE-1",
      "service_code": "decision.already_answered",
      "settlement": {"answerer": "alice", "channel": "web",
                     "answered_at": "2026-11-14T14:05:00Z",
                     "delivery_state": "delivered"}
    }
    """

    private let alreadyAnsweredPartialJSON = """
    {
      "error": "service_conflict",
      "detail": "D-RACE-2",
      "service_code": "decision.already_answered",
      "settlement": {"answerer": "", "channel": 7, "answered_at": null}
    }
    """

    func testAlreadyAnsweredErrorPreservesTheSettlement() async throws {
        let settledJSON = alreadyAnsweredSettledJSON
        let partialJSON = alreadyAnsweredPartialJSON
        ContractURLProtocol.handler = { request in
            let partial = request.url?.path.contains("D-RACE-2") == true
            let response = try XCTUnwrap(HTTPURLResponse(
                url: XCTUnwrap(request.url), statusCode: 409,
                httpVersion: nil, headerFields: ["Content-Type": "application/json"]))
            return (response, Data((partial ? partialJSON : settledJSON).utf8))
        }
        defer { ContractURLProtocol.handler = nil }
        let client = try makeClient(pendingKeys: try makePendingKeys())

        do {
            let _: JSONValue = try await client.post(
                "decisions/D-RACE-1/answer", body: ["choice": "approve"])
            XCTFail("an answer that lost the race must throw")
        } catch let error as APIError {
            XCTAssertEqual(error.httpStatus, 409)
            XCTAssertEqual(error.serviceCode, "decision.already_answered")
            XCTAssertEqual(error.settlement, DecisionSettlement(
                answerer: "alice", channel: "web",
                answeredAt: "2026-11-14T14:05:00Z", deliveryState: "delivered"))
        }
        do {
            let _: JSONValue = try await client.post(
                "decisions/D-RACE-2/answer", body: ["choice": "approve"])
            XCTFail("an answer that lost the race must throw")
        } catch let error as APIError {
            XCTAssertEqual(error.serviceCode, "decision.already_answered")
            let settlement = try XCTUnwrap(error.settlement)
            XCTAssertNil(settlement.answerer)
            XCTAssertNil(settlement.channel)
            XCTAssertNil(settlement.answeredAt)
            XCTAssertNil(settlement.deliveryState,
                         "a missing delivery state is never read as delivered")
        }
    }

    // MARK: - Shared notification contract (agentos/attention.py:build_notification_payload)

    /// Inline literal, not a bundled fixture: the shape mirrors the real
    /// `attention` field the server attaches to Work summaries, Work detail,
    /// and related Builds (`agentos/work_product.py:_attention_payload`),
    /// captured by hand from that function's documented output shape since
    /// this contract ships on a product endpoint outside
    /// `tools/verify_ios_contract.py --regenerate-fixtures`'s mission/decision
    /// capture scope.
    private let notificationPayloadValidJSON = """
    {
      "contract_version": 2,
      "tier": "NEEDS-YOU",
      "action": "Review the decision",
      "reason": "The reviewed change is ready for your decision.",
      "consequence": "Work on the affected goal remains blocked until it is resolved.",
      "recommendation": "Review the evidence and choose.",
      "affected_goal": "Ship the Work product",
      "controls": ["Review", "Revise", "Defer"],
      "title": "Agent OS decision",
      "episode_id": "decision-1",
      "build_id": "build-M-1"
    }
    """

    func testValidNotificationPayloadJSONDecodesThroughNotificationPayload() throws {
        let data = try XCTUnwrap(notificationPayloadValidJSON.data(using: .utf8))
        let payload = try makeSnakeCaseDecoder().decode(NotificationPayload.self, from: data)
        XCTAssertEqual(payload.contractVersion, 2)
        XCTAssertEqual(payload.tier, "NEEDS-YOU")
        XCTAssertEqual(payload.action, "Review the decision")
        XCTAssertEqual(payload.reason, "The reviewed change is ready for your decision.")
        XCTAssertEqual(payload.consequence,
                       "Work on the affected goal remains blocked until it is resolved.")
        XCTAssertEqual(payload.recommendation, "Review the evidence and choose.")
        XCTAssertEqual(payload.affectedGoal, "Ship the Work product")
        XCTAssertEqual(payload.controls, ["Review", "Revise", "Defer"])
        XCTAssertEqual(payload.legalControlList, ["Review", "Revise", "Defer"])
        XCTAssertEqual(payload.episodeId, "decision-1")
        XCTAssertEqual(payload.apiBuildId, "M-1")
    }

    func testShapeBrokenNotificationPayloadJSONFailsWithATypedDecodingError() throws {
        var broken = try XCTUnwrap(
            try JSONSerialization.jsonObject(
                with: XCTUnwrap(notificationPayloadValidJSON.data(using: .utf8))
            ) as? [String: Any])
        broken.removeValue(forKey: "affected_goal")
        let data = try JSONSerialization.data(withJSONObject: broken)
        XCTAssertThrowsError(
            try makeSnakeCaseDecoder().decode(NotificationPayload.self, from: data)
        ) { assertKeyNotFound($0, expectedKey: "affectedGoal") }
    }

    // MARK: - Notification preferences (agentos/attention.py:notification_preferences_projection)

    /// Inline literal carrying every key the projection emits, captured by
    /// hand from that function after saving 22:00-07:00 America/New_York.
    private let notificationPreferencesJSON = """
    {
      "quiet_hours": {"window": "22:00-07:00", "timezone": "America/New_York",
                      "active": false, "next_boundary_at": 1794366000.0},
      "summaries": {"max_count": 5, "max_age_seconds": 600},
      "delivery": {"web_queue": true, "push_devices": 1},
      "events": {
        "BLOCKED": {"interrupt": true, "summarized": false, "quiet_hours": "bypass",
                    "hold_down_seconds": 0, "arrives_in": ["web_queue", "push"]},
        "NEEDS-YOU": {"interrupt": true, "summarized": false, "quiet_hours": "defer",
                      "hold_down_seconds": 180,
                      "owner_required_bypasses_quiet_hours": true,
                      "arrives_in": ["web_queue", "push"]},
        "FYI": {"interrupt": false, "summarized": true, "quiet_hours": "defer",
                "arrives_in": ["web_queue", "push_digest"]}
      }
    }
    """

    func testNotificationPreferencesDecodeThroughTheRealModel() throws {
        let data = try XCTUnwrap(notificationPreferencesJSON.data(using: .utf8))
        let preferences = try makeSnakeCaseDecoder().decode(
            NotificationPreferences.self, from: data)
        XCTAssertEqual(preferences.quietHours.window, "22:00-07:00")
        XCTAssertEqual(preferences.quietHours.timezone, "America/New_York")
        XCTAssertFalse(preferences.quietHours.active)
        XCTAssertEqual(preferences.quietHours.nextBoundaryAt, 1794366000)
        XCTAssertEqual(preferences.summaries.maxCount, 5)
        XCTAssertEqual(preferences.summaries.maxAgeSeconds, 600)
        XCTAssertTrue(preferences.delivery.webQueue)
        XCTAssertEqual(preferences.delivery.pushDevices, 1)
        let blocked = try XCTUnwrap(preferences.events.blocked)
        XCTAssertEqual(blocked.quietHours, "bypass")
        XCTAssertEqual(blocked.holdDownSeconds, 0)
        let needsYou = try XCTUnwrap(preferences.events.needsYou)
        XCTAssertTrue(needsYou.interrupt)
        XCTAssertEqual(needsYou.holdDownSeconds, 180)
        XCTAssertEqual(needsYou.ownerRequiredBypassesQuietHours, true)
        let fyi = try XCTUnwrap(preferences.events.fyi)
        XCTAssertTrue(fyi.summarized)
        XCTAssertNil(fyi.holdDownSeconds)
        XCTAssertEqual(fyi.arrivesIn, ["web_queue", "push_digest"])

        let rows = preferences.tierRows
        XCTAssertEqual(rows.map(\.tier), ["BLOCKED", "NEEDS-YOU", "FYI"])
        XCTAssertEqual(rows.map(\.mode), ["Interrupts", "Interrupts", "Summarized"])
        XCTAssertEqual(rows[0].always, ["Always interrupts. This cannot be turned off."])
        XCTAssertEqual(rows[1].always, [
            "Owner-required decisions always interrupt, even in quiet hours. This cannot be turned off."])
        XCTAssertEqual(rows[1].delivery, "Interrupts after waiting 3 minutes, unless answered first.")
        XCTAssertEqual(rows[1].quiet,
            "Waits until quiet hours (22:00-07:00 America/New_York) end. Owner-required decisions still interrupt.")
        XCTAssertEqual(rows[2].delivery,
            "Summarized: sent together after 5 events or 10 minutes, whichever comes first.")
        XCTAssertEqual(rows[2].arrives, "Web queue, Push summary to 1 device")
        XCTAssertEqual(NotificationField.allCases.map(\.key), [
            "notify.quiet_hours", "notify.quiet_hours_timezone",
            "notify.digest_max_count", "notify.digest_max_age_seconds"])
    }

    func testSuccessfulSaveKeepsAcknowledgedValuesWhenRereadFails() throws {
        let previous = try makeSnakeCaseDecoder().decode(
            NotificationPreferences.self,
            from: XCTUnwrap(notificationPreferencesJSON.data(using: .utf8)))
        let outcome = NotificationSaveOutcome(attempted: 4, savedValues: [
            .quietHours: .text("21:00-06:00"), .timezone: .text("UTC"),
            .digestCount: .whole(10), .digestAge: .whole(1200)])
        let acknowledged = outcome.acknowledgedPreferences(from: previous)
        let shown = NotificationPreferences.afterSave(acknowledged: acknowledged, reread: nil)
        XCTAssertEqual(shown, acknowledged)
        XCTAssertNotEqual(shown, previous)
        XCTAssertEqual(shown.quietHours.window, "21:00-06:00")
        XCTAssertEqual(shown.quietHours.timezone, "UTC")
        XCTAssertEqual(shown.summaries.maxCount, 10)
        XCTAssertEqual(shown.summaries.maxAgeSeconds, 1200)
        XCTAssertEqual(NotificationPreferences.afterSave(
            acknowledged: acknowledged, reread: previous), previous)
    }

    func testRefusedQuietWindowMapsToTheWebRefusalCopy() async throws {
        nonisolated(unsafe) var posted: [String] = []
        ContractURLProtocol.handler = { request in
            posted.append(request.url?.path ?? "")
            let refused = request.url?.lastPathComponent == "notify.quiet_hours"
            let response = try XCTUnwrap(HTTPURLResponse(
                url: XCTUnwrap(request.url), statusCode: refused ? 400 : 200,
                httpVersion: nil, headerFields: ["Content-Type": "application/json"]))
            return (response, Data((refused
                ? #"{"error":"policy.quiet_hours_value"}"#
                : #"{"key":"notify.digest_max_count","value":100}"#).utf8))
        }
        defer { ContractURLProtocol.handler = nil }
        let client = try makeClient(pendingKeys: try makePendingKeys())
        let preferences = try makeSnakeCaseDecoder().decode(
            NotificationPreferences.self,
            from: XCTUnwrap(notificationPreferencesJSON.data(using: .utf8)))

        do {
            let _: JSONValue = try await client.post(
                "policy/notify.quiet_hours", body: ["value": "25:00-07:00"])
            XCTFail("a refused quiet window must throw")
        } catch {
            XCTAssertEqual(
                NotificationPreferences.refusalText(for: error, key: "notify.quiet_hours"),
                "Not saved. Use 24-hour HH:MM-HH:MM with a different start and end, such as 22:00-07:00.")
        }

        posted = []
        let writes = NotificationPolicyWrite.changed(
            [.quietHours: "25:00-07:00", .timezone: "America/New_York", .digestCount: "500"],
            from: preferences)
        XCTAssertEqual(writes.map(\.field), [.quietHours, .digestCount])
        XCTAssertEqual(writes.last?.value, NotificationPolicyValue.whole(500))
        let outcome = await NotificationPreferencesAPI.save(writes, using: client)
        XCTAssertEqual(posted, ["/api/agent/v1/policy/notify.quiet_hours",
                                "/api/agent/v1/policy/notify.digest_max_count"])
        XCTAssertEqual(outcome.refusals, [.quietHours:
            "Not saved. Use 24-hour HH:MM-HH:MM with a different start and end, such as 22:00-07:00."])
        XCTAssertEqual(outcome.acknowledgedPreferences(from: preferences).summaries.maxCount, 100)
        XCTAssertEqual(outcome.notes, [.digestCount: "Saved as 100, the nearest allowed value."])
        XCTAssertEqual(outcome.status, "1 value not saved. The rest are saved.")
    }

    // MARK: - Notification target (agentos/decision_packet.py:notification_target)

    /// Inline literals, one per Decision state. Their keys are held to a live
    /// response for the same state by
    /// `tests/test_decision_packet.py:NotificationTargetTest`.
    private let notificationTargetOpenJSON = """
    {
      "build_id": "build-1",
      "decision_id": "decision-1",
      "route": "/work#/builds/build-1/decision/decision-1",
      "open": true,
      "state": "open",
      "answer": null,
      "expiry": null
    }
    """

    private let notificationTargetAnsweredJSON = """
    {
      "build_id": "build-1",
      "decision_id": "decision-1",
      "route": "/work#/builds/build-1/decision/decision-1",
      "open": false,
      "state": "answered",
      "answer": {"choice": "approve", "approver": "Alice", "channel": "ios",
                 "answered_at": "2026-10-29T00:00:00.000Z"},
      "expiry": null
    }
    """

    private let notificationTargetExpiredJSON = """
    {
      "build_id": "build-1",
      "decision_id": "decision-1",
      "route": "/work#/builds/build-1/decision/decision-1",
      "open": true,
      "state": "expired",
      "answer": null,
      "expiry": {"expires_at": "2026-10-29T02:00:00Z", "withdrawn_at": null,
                 "reason": "expires_at_passed"}
    }
    """

    private func decodeNotificationTarget(_ json: String) throws -> NotificationTarget {
        try makeSnakeCaseDecoder().decode(
            NotificationTarget.self, from: XCTUnwrap(json.data(using: .utf8)))
    }

    func testOpenNotificationTargetDecodesThroughTheRealModel() throws {
        let target = try decodeNotificationTarget(notificationTargetOpenJSON)
        XCTAssertEqual(target.buildId, "build-1")
        XCTAssertEqual(target.decisionId, "decision-1")
        XCTAssertEqual(target.route, "/work#/builds/build-1/decision/decision-1")
        XCTAssertTrue(target.open)
        XCTAssertEqual(target.state, "open")
        XCTAssertNil(target.answer)
        XCTAssertNil(target.expiry)
    }

    func testAnsweredNotificationTargetNamesWhoAnsweredAndWhen() throws {
        let target = try decodeNotificationTarget(notificationTargetAnsweredJSON)
        XCTAssertFalse(target.open)
        XCTAssertEqual(target.state, "answered")
        XCTAssertEqual(target.answer, NotificationTarget.Answer(
            choice: "approve", approver: "Alice", channel: "ios",
            answeredAt: "2026-10-29T00:00:00.000Z"))
        XCTAssertNil(target.expiry)
    }

    func testExpiredNotificationTargetNamesItsDeadline() throws {
        let target = try decodeNotificationTarget(notificationTargetExpiredJSON)
        XCTAssertEqual(target.state, "expired")
        XCTAssertNil(target.answer)
        XCTAssertEqual(target.expiry, NotificationTarget.Expiry(
            expiresAt: "2026-10-29T02:00:00Z", withdrawnAt: nil,
            reason: "expires_at_passed"))
    }

    // MARK: - A lost response never becomes a second effect

    private func makePendingKeys() throws -> PendingMutationKeys {
        let suite = "agentos.contract-tests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defaults.removePersistentDomain(forName: suite)
        return PendingMutationKeys(defaults: defaults, defaultsKey: "pending")
    }

    private func makeClient(
        pendingKeys: PendingMutationKeys
    ) throws -> APIClient {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [ContractURLProtocol.self]
        let session = URLSession(configuration: configuration)
        return APIClient(
            baseURL: try XCTUnwrap(URL(string: "http://fixture.invalid")),
            token: "contract-token", session: session, longPollSession: session,
            mutationKeys: pendingKeys)
    }

    func testRetryAfterLostResponseReusesTheIdempotencyKey() async throws {
        nonisolated(unsafe) var seenKeys: [String] = []
        nonisolated(unsafe) var attempts = 0
        ContractURLProtocol.handler = { request in
            attempts += 1
            seenKeys.append(request.value(forHTTPHeaderField: "Idempotency-Key") ?? "")
            // First attempt: the server may have committed, but the phone
            // never hears back.
            if attempts == 1 { throw URLError(.networkConnectionLost) }
            let response = try XCTUnwrap(HTTPURLResponse(
                url: XCTUnwrap(request.url), statusCode: 200,
                httpVersion: nil, headerFields: ["Content-Type": "application/json"]))
            return (response, Data(#"{"ok": true}"#.utf8))
        }
        defer { ContractURLProtocol.handler = nil }
        let pendingKeys = try makePendingKeys()
        let client = try makeClient(pendingKeys: pendingKeys)
        struct Body: Encodable { var text = "ship it"; var repoRoot = "/repos/widget" }

        do {
            let _: JSONValue = try await client.post("ideas", body: Body())
            XCTFail("the first attempt must surface the lost response")
        } catch let error as APIError {
            XCTAssertEqual(error.httpStatus, 0)
        }
        let _: JSONValue = try await client.post("ideas", body: Body())
        // Same intent after a definitive answer is a new intent.
        let _: JSONValue = try await client.post("ideas", body: Body())

        XCTAssertEqual(seenKeys.count, 3)
        XCTAssertFalse(seenKeys[0].isEmpty)
        XCTAssertEqual(seenKeys[0], seenKeys[1],
                       "the retry must replay the original key")
        XCTAssertNotEqual(seenKeys[1], seenKeys[2],
                          "a resolved intent must not reuse its key")
    }

    func testDefinitiveRejectionReleasesTheKey() async throws {
        nonisolated(unsafe) var seenKeys: [String] = []
        ContractURLProtocol.handler = { request in
            seenKeys.append(request.value(forHTTPHeaderField: "Idempotency-Key") ?? "")
            let response = try XCTUnwrap(HTTPURLResponse(
                url: XCTUnwrap(request.url), statusCode: 409,
                httpVersion: nil, headerFields: ["Content-Type": "application/json"]))
            return (response, Data(#"{"error":"approve.state_invalid"}"#.utf8))
        }
        defer { ContractURLProtocol.handler = nil }
        let client = try makeClient(pendingKeys: try makePendingKeys())
        for _ in 0..<2 {
            do {
                let _: JSONValue = try await client.post("missions/M-1/approve", body: EmptyBody())
                XCTFail("a 409 must throw")
            } catch let error as APIError {
                XCTAssertEqual(error.httpStatus, 409)
            }
        }
        XCTAssertEqual(seenKeys.count, 2)
        XCTAssertNotEqual(seenKeys[0], seenKeys[1],
                          "a 4xx is a definitive answer; the next tap is a new intent")
    }

    func testIntentIsStableAcrossEncodesOfTheSameBody() throws {
        struct Answer: Encodable {
            var choice = "approve"; var actor = "brian"
            var overridePreflight: Bool? = nil; var preflightOverrideReason: String? = nil
            var extra = ["zeta": 1, "alpha": 2, "mid": 3]
        }
        let route = "/api/agent/v1/decisions/D-1/answer"
        let intents = try (0..<5).map { _ in
            PendingMutationKeys.intent(route: route, body: try APIClient.encoder().encode(Answer()))
        }
        XCTAssertEqual(Set(intents).count, 1, "one intent must hash to one identity")
        let text = String(decoding: try APIClient.encoder().encode(Answer()), as: UTF8.self)
        XCTAssertTrue(text.hasPrefix(#"{"actor":"brian","choice":"approve","extra":{"alpha":2,"mid":3,"zeta":1}"#), text)
    }

    func testPendingKeySurvivesRelaunchAndDistinguishesIntents() throws {
        let suite = "agentos.contract-tests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defaults.removePersistentDomain(forName: suite)
        let first = PendingMutationKeys(defaults: defaults, defaultsKey: "pending")
        let approve = PendingMutationKeys.intent(
            route: "/api/agent/v1/missions/M-1/approve", body: Data(#"{"digest":"a"}"#.utf8))
        let approveOther = PendingMutationKeys.intent(
            route: "/api/agent/v1/missions/M-1/approve", body: Data(#"{"digest":"b"}"#.utf8))
        let key = first.key(for: approve)

        // A new process reading the same store sees the same pending key.
        let relaunched = PendingMutationKeys(defaults: defaults, defaultsKey: "pending")
        XCTAssertEqual(relaunched.key(for: approve), key)
        XCTAssertNotEqual(relaunched.key(for: approveOther), key)
        XCTAssertTrue(relaunched.isPending(approve))

        relaunched.resolve(approve)
        XCTAssertFalse(first.isPending(approve))
        XCTAssertNotEqual(first.key(for: approve), key)

        // Keys past their age are not replayed against a stale world.
        let old = PendingMutationKeys(
            defaults: defaults, defaultsKey: "aged", maxAge: 60)
        let agedKey = old.key(for: approve, now: Date(timeIntervalSince1970: 1_000))
        XCTAssertNotEqual(
            old.key(for: approve, now: Date(timeIntervalSince1970: 1_000 + 61)), agedKey)
    }

    func testCallerSuppliedKeyBypassesThePendingStore() async throws {
        nonisolated(unsafe) var seenKey = ""
        ContractURLProtocol.handler = { request in
            seenKey = request.value(forHTTPHeaderField: "Idempotency-Key") ?? ""
            let response = try XCTUnwrap(HTTPURLResponse(
                url: XCTUnwrap(request.url), statusCode: 200,
                httpVersion: nil, headerFields: ["Content-Type": "application/json"]))
            return (response, Data(#"{"ok": true}"#.utf8))
        }
        defer { ContractURLProtocol.handler = nil }
        let client = try makeClient(pendingKeys: try makePendingKeys())
        let _: JSONValue = try await client.post(
            "work", body: EmptyBody(), idempotencyKey: "explicit-key", agent: false)
        XCTAssertEqual(seenKey, "explicit-key")
    }

    // MARK: - An unreadable events page keeps the server's continuation

    func testEventPageWithOnlyUnreadableRowsStillAdvancesTheCursor() throws {
        let json = #"""
        {
          "events": [{"mission_id": "M-1", "event": {"kind": "run"}}],
          "pagination": {"limit": 100, "returned": 1, "has_more": true,
                         "next_cursor": "01J0000000000000000000C2", "truncated": true}
        }
        """#
        let page = try makeSnakeCaseDecoder().decode(
            EventPage.self, from: XCTUnwrap(json.data(using: .utf8)))
        XCTAssertTrue(page.events.isEmpty, "a row without a cursor is unreadable")
        XCTAssertEqual(page.dropped, 1)
        XCTAssertTrue(page.hasMore)
        XCTAssertEqual(page.continuation(from: "01J0000000000000000000C1"),
                       "01J0000000000000000000C2")
    }

    func testEventPageFallsBackToTheLastReadableRowThenStaysPut() throws {
        let readable = #"""
        {"events": [{"cursor": "01J0000000000000000000C5", "mission_id": "M-1"}]}
        """#
        let page = try makeSnakeCaseDecoder().decode(
            EventPage.self, from: XCTUnwrap(readable.data(using: .utf8)))
        XCTAssertEqual(page.dropped, 0)
        XCTAssertEqual(page.continuation(from: "C1"), "01J0000000000000000000C5")

        let empty = #"""
        {"events": [], "pagination": {"has_more": false, "next_cursor": null}}
        """#
        let quiet = try makeSnakeCaseDecoder().decode(
            EventPage.self, from: XCTUnwrap(empty.data(using: .utf8)))
        XCTAssertEqual(quiet.continuation(from: "C1"), "C1")
    }

    private func repositoryRows(_ json: String) throws -> [JSONValue] {
        try JSONDecoder().decode(
            [JSONValue].self, from: XCTUnwrap(json.data(using: .utf8)))
    }

    func testRepositoryChoicesLabelNumberedCoreCheckoutsBySlug() throws {
        let rows = try repositoryRows(#"""
        [
          {"root": "/data/agentos/repositories/0", "slug": "btmerr/agent-os-0"},
          {"root": "/data/agentos/repositories/1", "slug": "btmerr/agent-os-1"},
          {"root": "/data/agentos/repositories/2", "slug": "btmerr/agent-os-2"},
          {"root": "/data/agentos/repositories/3", "slug": "btmerr/agent-os-3"},
          {"root": "/data/agentos/repositories/4", "slug": "btmerr/agent-os-4"},
          {"root": "/data/agentos/repositories/5", "slug": "btmerr/agent-os-5"},
          {"root": "/data/agentos/repositories/6", "slug": "btmerr/agent-os-6"},
          {"root": "/data/agentos/repositories/7", "slug": "btmerr/agent-os-7"},
          {"root": "/repos/scratch"}
        ]
        """#)
        let choices = Format.repositoryChoices(rows)
        XCTAssertEqual(choices.count, 9)
        for index in 0...7 {
            XCTAssertEqual(choices[index].label, "btmerr/agent-os-\(index)")
            XCTAssertEqual(choices[index].root, "/data/agentos/repositories/\(index)")
            XCTAssertEqual(choices[index].roots, ["/data/agentos/repositories/\(index)"])
        }
        XCTAssertFalse(choices.contains { $0.label == "0" })
        XCTAssertEqual(choices[8].label, "scratch", "a slugless row keeps its last path segment")
        XCTAssertEqual(choices[8].roots, ["/repos/scratch"])
    }

    func testRepositoryChoicesCollapseRootsSharingOneSlug() throws {
        let rows = try repositoryRows(#"""
        [
          {"root": "/data/agentos/repositories/0", "slug": "btmerr/agent-os",
           "aliases": ["/data/agentos/repository"]},
          {"root": "/data/agentos/repositories/1", "slug": "BTMERR/Agent-OS"}
        ]
        """#)
        let choices = Format.repositoryChoices(rows)
        let choice = try XCTUnwrap(choices.single)
        XCTAssertEqual(choice.label, "btmerr/agent-os")
        XCTAssertEqual(choice.root, "/data/agentos/repositories/0")
        XCTAssertTrue(choice.roots.contains("/data/agentos/repositories/0"))
        XCTAssertTrue(choice.roots.contains("/data/agentos/repositories/1"))
        XCTAssertTrue(choice.roots.contains("/data/agentos/repository"))
    }

    func testRepoNameLabelsNumberedCoreCheckoutsBySlug() throws {
        let rows = try repositoryRows(#"""
        [
          {"root": "/data/agentos/repositories/0", "slug": " btmerr/agent-os-0 ",
           "aliases": ["/data/agentos/repository"]},
          {"root": "/data/agentos/repositories/1", "slug": "btmerr/agent-os-1"},
          {"root": "/data/agentos/repositories/2", "slug": "btmerr/agent-os-2"},
          {"root": "/data/agentos/repositories/3", "slug": "btmerr/agent-os-3"},
          {"root": "/data/agentos/repositories/4", "slug": "btmerr/agent-os-4"},
          {"root": "/data/agentos/repositories/5", "slug": "btmerr/agent-os-5"},
          {"root": "/data/agentos/repositories/6", "slug": "btmerr/agent-os-6"},
          {"root": "/data/agentos/repositories/7", "slug": "btmerr/agent-os-7"}
        ]
        """#)
        Format.indexRepositorySlugs(rows)
        defer { Format.indexRepositorySlugs([]) }
        for index in 0...7 {
            XCTAssertEqual(
                Format.repoName("/data/agentos/repositories/\(index)"),
                "btmerr/agent-os-\(index)")
        }
        XCTAssertEqual(
            Format.repoName("/data/agentos/repository"), "btmerr/agent-os-0",
            "an alias labels by its row's slug")
    }

    func testRepoNameFallsBackToLastSegmentWithoutASlug() throws {
        let rows = try repositoryRows(#"""
        [
          {"root": "/repos/scratch"},
          {"root": "/repos/blank", "slug": "   "}
        ]
        """#)
        Format.indexRepositorySlugs(rows)
        defer { Format.indexRepositorySlugs([]) }
        XCTAssertEqual(Format.repoName("/repos/scratch"), "scratch")
        XCTAssertEqual(Format.repoName("/repos/blank"), "blank")
        XCTAssertEqual(Format.repoName("/elsewhere/agent-os-v1"), "agent-os-v1")
        XCTAssertEqual(Format.repoName(nil), "?")
    }

    func testRepositoryChoicesSkipOffHostRowsThatStillLabelBySlug() throws {
        let rows = try repositoryRows(#"""
        [
          {"root": "/data/agentos/repositories/0", "slug": "btmerr/agent-os",
           "on_this_host": true},
          {"root": "/Users/owner/src/notes", "slug": "btmerr/notes",
           "aliases": ["/Users/owner/notes"], "on_this_host": false},
          {"root": "/data/agentos/repositories/1", "slug": "btmerr/site"}
        ]
        """#)
        Format.indexRepositorySlugs(rows)
        defer { Format.indexRepositorySlugs([]) }
        let choices = Format.repositoryChoices(rows)
        XCTAssertEqual(choices.map(\.label), ["btmerr/agent-os", "btmerr/site"])
        XCTAssertFalse(choices.contains { $0.roots.contains("/Users/owner/src/notes") })
        XCTAssertEqual(Format.repoName("/Users/owner/src/notes"), "btmerr/notes")
        XCTAssertEqual(Format.repoName("/Users/owner/notes"), "btmerr/notes")
    }
}

private extension Collection {
    var single: Element? { count == 1 ? first : nil }
}
