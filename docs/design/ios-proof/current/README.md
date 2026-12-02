# Current native product proof

These images are deterministic **iOS Simulator** evidence for the shipped
Work / Builds / Library app shell and the Operator destinations reachable
from Work. They are not physical-device proof.

The fixture server is `tools/verify_work_browser.py --serve-only`; the app is
the current Debug simulator build with APNs disabled so system permission UI
does not obscure product screenshots. `manifest.json` binds the captures to
the native surface sources and records the exercised destinations.

The PNGs directly under `docs/design/ios-proof/` predate the consumer product
reset and remain only as historical operator-shell evidence.

## Recapture

To recapture the XCUITest simulator proofs:

1. Start the fixture server: `python3 tools/verify_work_browser.py --serve-only`.
   It serves http://127.0.0.1:8767 with token `proof-token`. Some UITest files
   mention extra `--serve-only` flags in comments; keep this documented start
   unless the suite file says otherwise.
2. Boot the iPhone 17 Pro simulator.
3. Run `xcodebuild test -project apps/ios/AgentOS.xcodeproj -scheme AgentOS
   -destination 'platform=iOS Simulator,name=iPhone 17 Pro'
   -only-testing:AgentOSUITests/<suite>/<method>` for each unique XCUITest
   `capture_method` in `manifest.json`:
   - `-only-testing:AgentOSUITests/RemainingNativeInteractionsUITests/testWorkHandoffStartsPlanningFromExactRevision`
   - `-only-testing:AgentOSUITests/RemainingNativeInteractionsUITests/testWorkHandoffRemainsReachableAtAccessibilitySize`
   - `-only-testing:AgentOSUITests/RemainingNativeInteractionsUITests/testBrainReviewDecisionStaysInsideOperatorNavigation`
   - `-only-testing:AgentOSUITests/RemainingNativeInteractionsUITests/testBrainDashboardKeepsGoalActionsSecondary`
   - `-only-testing:AgentOSUITests/RemainingNativeInteractionsUITests/testWorkAttentionCardRendersPayloadAndControlRoutesToBuild`
   - `-only-testing:AgentOSUITests/WorkNoteEditingUITests/testDraftSurvivesRelaunchAndSavesExactRevision`
   - `-only-testing:AgentOSUITests/BuildRecoveryUITests/testFailedBuildRecoveryOpensItsSourceWork`
   - `-only-testing:AgentOSUITests/WorkCreationUITests/testValidationCancelFailureRetryAndSharedProjection`
   - `-only-testing:AgentOSUITests/WorkSuggestionUITests/testAskAddsQuestionToUnsavedDraftWithoutUsingSuggestion`
   - `-only-testing:AgentOSUITests/WorkSuggestionUITests/testUseAndUndoAppendExactNativeRevisions`
4. Captures land under their capture names as PNGs in per-suite directories
   (from the UITest sources): RemainingNativeInteractionsUITests writes
   /tmp/agentos-native-interaction-ui-proof/, WorkNoteEditingUITests writes
   /tmp/agentos-work-note-ui-proof/, BuildRecoveryUITests writes
   /tmp/agentos-build-recovery-ui-proof/, WorkCreationUITests writes
   /tmp/agentos-work-create-ui-proof/, and WorkSuggestionUITests writes
   /tmp/agentos-work-suggestion-ui-proof/. Copy each capture onto its
   manifest file name under `docs/design/ios-proof/current/`.
5. Update `sha256` and `source_commit` on each refreshed manifest entry, run
   `python3 tools/verify_ios_proof.py --advance-source-digest`, then confirm
   `python3 tools/verify_ios_proof.py` prints `Native proof: PASS`.

Only code that renders the captured pixels belongs in `source_files`: native
app code, UI-test capture code, and the fixture server. Backend `agentos/`
modules do not run in this fixture-driven visual proof and must not be listed.

`capture_method` values that start with `simctl` are not this xcodebuild
procedure.
