# Work and Build capabilities

DO NOT HAND EDIT. `agentos/work_contract_matrix.py` renders this page from
each client's contract source, and `tests/test_docs_consistency.py` fails when
the page and the code differ. Regenerate with:

`python3 -m agentos.work_contract_matrix --write`

`python3 -m agentos.work_contract_matrix --check` compares without writing.
Both commands read files only. They need no network and no running service.

A row is one Work or Build operation: a route under `work`, `builds` or
`missions` (a Build is a Mission record). A cell names the API version that
the client calls. "no" means the client's contract source has no request for
that route. Request and response bodies are in `docs/AGENT_API.md` and
`docs/MCP.md`.

## Clients and contract versions

| Client | Contract source | Versions |
| --- | --- | --- |
| Authenticated HTTP | `agentos/server.py` `_GET_ROUTES`, `_POST_ROUTES` (agent rows) | Agent API v1 (`/api/agent/v1`), bearer token |
| MCP | `agentos/mcp.py` `TOOLS` | server version 1; protocol 2024-11-05, 2025-03-26, 2025-06-18 (default 2025-06-18); calls Agent API v1 |
| Terminal | `agentos/work_cli.py` `capabilities()` | output schema `agent-os.work-cli.v1`; calls Agent API v1; exit codes success 0, usage 2, unauthenticated 3, stale_revision 4, not_found 5, server_rejection 6, unreachable 7 |
| Web | `agentos/web/work*.js` requests | Product API v1 (`/api/v1`) |
| iOS | `apps/ios/AgentOS` `APIClient` get and post calls | agent namespace Agent API v1 (`/api/agent/v1`); product namespace Product API v1 (`/api/v1`) |

## Support

| Operation | Authenticated HTTP | MCP | Terminal | Web | iOS |
| --- | --- | --- | --- | --- | --- |
| `GET /builds` | Agent API v1 | Agent API v1 | no | Product API v1 | Product API v1 |
| `GET /builds/{build_id}` | Agent API v1 | Agent API v1 | Agent API v1 | Product API v1 | Product API v1 |
| `GET /builds/{build_id}/authority` | Agent API v1 | no | no | no | no |
| `GET /builds/{build_id}/explanation` | Agent API v1 | Agent API v1 | no | Product API v1 | no |
| `GET /builds/{build_id}/review-drafts` | Agent API v1 | no | no | Product API v1 | no |
| `POST /builds/{build_id}/review-drafts` | Agent API v1 | no | no | Product API v1 | no |
| `POST /builds/{build_id}/review-drafts/{review_draft_id}/discard` | Agent API v1 | no | no | no | no |
| `POST /builds/{build_id}/review-drafts/{review_draft_id}/submit` | Agent API v1 | no | no | Product API v1 | no |
| `POST /builds/{build_id}/review-feedback` | Agent API v1 | Agent API v1 | Agent API v1 | no | no |
| `GET /builds/{build_id}/review-threads` | Agent API v1 | no | no | Product API v1 | no |
| `POST /builds/{build_id}/review-threads` | Agent API v1 | no | no | no | no |
| `POST /builds/{build_id}/review-threads/{review_thread_id}/mark` | Agent API v1 | no | no | Product API v1 | no |
| `GET /missions` | Agent API v1 | Agent API v1 | no | no | Agent API v1 |
| `GET /missions/{mission_id}` | Agent API v1 | Agent API v1 | no | no | Agent API v1 |
| `POST /missions/{mission_id}/accept-result` | Agent API v1 | Agent API v1 | no | Product API v1 | Agent API v1 |
| `POST /missions/{mission_id}/approve` | Agent API v1 | Agent API v1 | no | no | Agent API v1 |
| `POST /missions/{mission_id}/cancel` | Agent API v1 | Agent API v1 | no | no | Agent API v1 |
| `POST /missions/{mission_id}/deliver` | Agent API v1 | no | no | Product API v1 | no |
| `GET /missions/{mission_id}/escaped-defects` | Agent API v1 | no | no | no | no |
| `POST /missions/{mission_id}/escaped-defects` | Agent API v1 | no | no | no | no |
| `GET /missions/{mission_id}/evidence-pack` | Agent API v1 | Agent API v1 | Agent API v1 | no | no |
| `GET /missions/{mission_id}/false-blocks` | Agent API v1 | no | no | no | no |
| `POST /missions/{mission_id}/false-blocks` | Agent API v1 | no | no | no | no |
| `GET /missions/{mission_id}/owner-effort` | Agent API v1 | no | no | no | no |
| `POST /missions/{mission_id}/owner-effort` | Agent API v1 | no | no | no | no |
| `GET /missions/{mission_id}/protected-acceptance` | Agent API v1 | no | no | no | no |
| `GET /missions/{mission_id}/replay` | Agent API v1 | Agent API v1 | no | no | no |
| `POST /missions/{mission_id}/retry-delivery` | Agent API v1 | Agent API v1 | no | Product API v1 | Agent API v1 |
| `POST /missions/{mission_id}/retry-pipeline` | Agent API v1 | Agent API v1 | Agent API v1 | Product API v1 | Agent API v1 |
| `POST /missions/{mission_id}/retry-run` | Agent API v1 | Agent API v1 | no | Product API v1 | Agent API v1 |
| `POST /missions/{mission_id}/run` | Agent API v1 | Agent API v1 | no | Product API v1 | Agent API v1 |
| `GET /missions/{mission_id}/stream` | Agent API v1 | Agent API v1 | no | no | Agent API v1 |
| `GET /work` | Agent API v1 | Agent API v1 | Agent API v1 | Product API v1 | Product API v1 |
| `POST /work` | Agent API v1 | Agent API v1 | Agent API v1 | Product API v1 | Agent API v1 |
| `GET /work/{work_id}` | Agent API v1 | Agent API v1 | Agent API v1 | Product API v1 | Product API v1 |
| `POST /work/{work_id}/handle` | Agent API v1 | Agent API v1 | Agent API v1 | Product API v1 | Product API v1 |
| `POST /work/{work_id}/revisions` | Agent API v1 | Agent API v1 | Agent API v1 | Product API v1 | Agent API v1 |
| `POST /work/{work_id}/suggestions/{suggestion_id}/accept` | Agent API v1 | no | no | Product API v1 | Agent API v1 |
| `POST /work/{work_id}/undo` | Agent API v1 | no | no | Product API v1 | Agent API v1 |
| `GET /work/{work_id}/visual-versions` | no | no | no | Product API v1 | no |
| `POST /work/{work_id}/visual-versions` | no | no | no | Product API v1 | no |
| `POST /work/{work_id}/visual-versions/{visual_version_id}/known-good` | no | no | no | Product API v1 | no |
| `POST /work/{work_id}/visual-versions/{visual_version_id}/restore` | no | no | no | Product API v1 | no |

43 operations. Supported per client: Authenticated HTTP 39, MCP 21, Terminal 9, Web 25, iOS 19.

## Examples

### `GET /builds`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" "$AGENTOS_URL/api/agent/v1/builds"`
- MCP (Agent API v1): `{"name": "list_builds", "arguments": {}}`
- Web (Product API v1): `listBuilds` in `agentos/web/work-api.js`
- iOS (Product API v1): `load` in `apps/ios/AgentOS/Screens/ConsumerViews.swift`
- iOS (Product API v1): `loadOlderBuilds` in `apps/ios/AgentOS/Screens/ConsumerViews.swift`

### `GET /builds/{build_id}`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" "$AGENTOS_URL/api/agent/v1/builds/{build_id}"`
- MCP (Agent API v1): `{"name": "show_build", "arguments": {"mission_id": "<mission_id>"}}`
- Terminal (Agent API v1): `agentos work follow 01M3TCDWT3J85P2TP87V578XFS --once --json`
- Terminal (Agent API v1): `agentos work result 01M3TCDWT3J85P2TP87V578XFS --json`
- Web (Product API v1): `getBuild` in `agentos/web/work-api.js`
- iOS (Product API v1): `load` in `apps/ios/AgentOS/Screens/ConsumerViews.swift`

### `GET /builds/{build_id}/authority`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" "$AGENTOS_URL/api/agent/v1/builds/{build_id}/authority"`

### `GET /builds/{build_id}/explanation`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" "$AGENTOS_URL/api/agent/v1/builds/{build_id}/explanation"`
- MCP (Agent API v1): `{"name": "explain_build", "arguments": {"mission_id": "<mission_id>"}}`
- Web (Product API v1): `getBuildExplanation` in `agentos/web/work-api.js`

### `GET /builds/{build_id}/review-drafts`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" "$AGENTOS_URL/api/agent/v1/builds/{build_id}/review-drafts"`
- Web (Product API v1): `mountReviewThreads` in `agentos/web/work-review-threads.js`

### `POST /builds/{build_id}/review-drafts`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" -X POST -H "Content-Type: application/json" -d @request.json "$AGENTOS_URL/api/agent/v1/builds/{build_id}/review-drafts"`
- Web (Product API v1): `mountReviewThreads` in `agentos/web/work-review-threads.js`

### `POST /builds/{build_id}/review-drafts/{review_draft_id}/discard`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" -X POST -H "Content-Type: application/json" -d @request.json "$AGENTOS_URL/api/agent/v1/builds/{build_id}/review-drafts/{review_draft_id}/discard"`

### `POST /builds/{build_id}/review-drafts/{review_draft_id}/submit`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" -X POST -H "Content-Type: application/json" -d @request.json "$AGENTOS_URL/api/agent/v1/builds/{build_id}/review-drafts/{review_draft_id}/submit"`
- Web (Product API v1): `mountReviewThreads` in `agentos/web/work-review-threads.js`

### `POST /builds/{build_id}/review-feedback`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" -X POST -H "Content-Type: application/json" -d '{}' "$AGENTOS_URL/api/agent/v1/builds/{build_id}/review-feedback"`
- MCP (Agent API v1): `{"name": "request_build_changes", "arguments": {"mission_id": "<mission_id>"}}`
- Terminal (Agent API v1): `agentos work request-changes 01M3TCDWT3J85P2TP87V578XFS --json`

### `GET /builds/{build_id}/review-threads`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" "$AGENTOS_URL/api/agent/v1/builds/{build_id}/review-threads"`
- Web (Product API v1): `mountReviewThreads` in `agentos/web/work-review-threads.js`

### `POST /builds/{build_id}/review-threads`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" -X POST -H "Content-Type: application/json" -d @request.json "$AGENTOS_URL/api/agent/v1/builds/{build_id}/review-threads"`

### `POST /builds/{build_id}/review-threads/{review_thread_id}/mark`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" -X POST -H "Content-Type: application/json" -d @request.json "$AGENTOS_URL/api/agent/v1/builds/{build_id}/review-threads/{review_thread_id}/mark"`
- Web (Product API v1): `mountReviewThreads` in `agentos/web/work-review-threads.js`

### `GET /missions`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" "$AGENTOS_URL/api/agent/v1/missions"`
- MCP (Agent API v1): `{"name": "list_missions", "arguments": {}}`
- iOS (Agent API v1): `fetchMissionPage` in `apps/ios/AgentOS/Store/AppStore.swift`

### `GET /missions/{mission_id}`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" "$AGENTOS_URL/api/agent/v1/missions/{mission_id}"`
- MCP (Agent API v1): `{"name": "show_mission", "arguments": {"mission_id": "<mission_id>"}}`
- iOS (Agent API v1): `refreshMission` in `apps/ios/AgentOS/Store/AppStore.swift`
- iOS (Agent API v1): `refreshPayloadModel` in `apps/ios/AgentOS/Screens/MissionDetailView.swift`

### `POST /missions/{mission_id}/accept-result`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" -X POST -H "Content-Type: application/json" -d '{"result_digest": "<result_digest>"}' "$AGENTOS_URL/api/agent/v1/missions/{mission_id}/accept-result"`
- MCP (Agent API v1): `{"name": "accept_result", "arguments": {"mission_id": "<mission_id>", "result_digest": "<result_digest>"}}`
- Web (Product API v1): `acceptBuildResult` in `agentos/web/work-api.js`
- iOS (Agent API v1): `confirmResult` in `apps/ios/AgentOS/Screens/ConsumerViews.swift`

### `POST /missions/{mission_id}/approve`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" -X POST -H "Content-Type: application/json" -d '{"digest": "<digest>", "base_commit": "<base_commit>"}' "$AGENTOS_URL/api/agent/v1/missions/{mission_id}/approve"`
- MCP (Agent API v1): `{"name": "approve_mission", "arguments": {"mission_id": "<mission_id>", "digest": "<digest>", "base_commit": "<base_commit>"}}`
- iOS (Agent API v1): `approveMission` in `apps/ios/AgentOS/Store/AppStore.swift`

### `POST /missions/{mission_id}/cancel`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" -X POST -H "Content-Type: application/json" -d '{}' "$AGENTOS_URL/api/agent/v1/missions/{mission_id}/cancel"`
- MCP (Agent API v1): `{"name": "cancel_mission", "arguments": {"mission_id": "<mission_id>"}}`
- iOS (Agent API v1): `missionCommand` in `apps/ios/AgentOS/Store/AppStore.swift`

### `POST /missions/{mission_id}/deliver`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" -X POST -H "Content-Type: application/json" -d @request.json "$AGENTOS_URL/api/agent/v1/missions/{mission_id}/deliver"`
- Web (Product API v1): `deliverBuild` in `agentos/web/work-api.js`

### `GET /missions/{mission_id}/escaped-defects`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" "$AGENTOS_URL/api/agent/v1/missions/{mission_id}/escaped-defects"`

### `POST /missions/{mission_id}/escaped-defects`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" -X POST -H "Content-Type: application/json" -d @request.json "$AGENTOS_URL/api/agent/v1/missions/{mission_id}/escaped-defects"`

### `GET /missions/{mission_id}/evidence-pack`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" "$AGENTOS_URL/api/agent/v1/missions/{mission_id}/evidence-pack"`
- MCP (Agent API v1): `{"name": "evidence_pack", "arguments": {"mission_id": "<mission_id>"}}`
- Terminal (Agent API v1): `agentos work proof 01M3TCDWT3J85P2TP87V578XFS --json`

### `GET /missions/{mission_id}/false-blocks`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" "$AGENTOS_URL/api/agent/v1/missions/{mission_id}/false-blocks"`

### `POST /missions/{mission_id}/false-blocks`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" -X POST -H "Content-Type: application/json" -d @request.json "$AGENTOS_URL/api/agent/v1/missions/{mission_id}/false-blocks"`

### `GET /missions/{mission_id}/owner-effort`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" "$AGENTOS_URL/api/agent/v1/missions/{mission_id}/owner-effort"`

### `POST /missions/{mission_id}/owner-effort`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" -X POST -H "Content-Type: application/json" -d @request.json "$AGENTOS_URL/api/agent/v1/missions/{mission_id}/owner-effort"`

### `GET /missions/{mission_id}/protected-acceptance`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" "$AGENTOS_URL/api/agent/v1/missions/{mission_id}/protected-acceptance"`

### `GET /missions/{mission_id}/replay`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" "$AGENTOS_URL/api/agent/v1/missions/{mission_id}/replay"`
- MCP (Agent API v1): `{"name": "mission_replay", "arguments": {"mission_id": "<mission_id>"}}`

### `POST /missions/{mission_id}/retry-delivery`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" -X POST -H "Content-Type: application/json" -d '{}' "$AGENTOS_URL/api/agent/v1/missions/{mission_id}/retry-delivery"`
- MCP (Agent API v1): `{"name": "retry_delivery", "arguments": {"mission_id": "<mission_id>"}}`
- Web (Product API v1): `retryBuild` in `agentos/web/work-api.js`
- iOS (Agent API v1): `missionCommand` in `apps/ios/AgentOS/Store/AppStore.swift`

### `POST /missions/{mission_id}/retry-pipeline`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" -X POST -H "Content-Type: application/json" -d '{}' "$AGENTOS_URL/api/agent/v1/missions/{mission_id}/retry-pipeline"`
- MCP (Agent API v1): `{"name": "retry_pipeline", "arguments": {"mission_id": "<mission_id>"}}`
- Terminal (Agent API v1): `agentos work recover 01M3TCDWT3J85P2TP87V578XFS --json`
- Web (Product API v1): `retryBuild` in `agentos/web/work-api.js`
- iOS (Agent API v1): `missionCommand` in `apps/ios/AgentOS/Store/AppStore.swift`

### `POST /missions/{mission_id}/retry-run`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" -X POST -H "Content-Type: application/json" -d '{}' "$AGENTOS_URL/api/agent/v1/missions/{mission_id}/retry-run"`
- MCP (Agent API v1): `{"name": "retry_run", "arguments": {"mission_id": "<mission_id>"}}`
- Web (Product API v1): `retryBuild` in `agentos/web/work-api.js`
- iOS (Agent API v1): `missionCommand` in `apps/ios/AgentOS/Store/AppStore.swift`

### `POST /missions/{mission_id}/run`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" -X POST -H "Content-Type: application/json" -d '{}' "$AGENTOS_URL/api/agent/v1/missions/{mission_id}/run"`
- MCP (Agent API v1): `{"name": "start_run", "arguments": {"mission_id": "<mission_id>"}}`
- Web (Product API v1): `startBuild` in `agentos/web/work-api.js`
- iOS (Agent API v1): `missionCommand` in `apps/ios/AgentOS/Store/AppStore.swift`

### `GET /missions/{mission_id}/stream`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" "$AGENTOS_URL/api/agent/v1/missions/{mission_id}/stream"`
- MCP (Agent API v1): `{"name": "mission_stream", "arguments": {"mission_id": "<mission_id>"}}`
- iOS (Agent API v1): `missionStream` in `apps/ios/AgentOS/API/APIClient.swift`

### `GET /work`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" "$AGENTOS_URL/api/agent/v1/work"`
- MCP (Agent API v1): `{"name": "list_work", "arguments": {}}`
- Terminal (Agent API v1): `agentos work find --limit 20 --json`
- Web (Product API v1): `listWork` in `agentos/web/work-api.js`
- Web (Product API v1): `work` in `agentos/web/work-library-sections.js`
- iOS (Product API v1): `load` in `apps/ios/AgentOS/Screens/ConsumerViews.swift`
- iOS (Product API v1): `loadOlderWork` in `apps/ios/AgentOS/Screens/ConsumerViews.swift`

### `POST /work`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" -X POST -H "Content-Type: application/json" -d '{"text": "<text>", "repo_root": "<repo_root>"}' "$AGENTOS_URL/api/agent/v1/work"`
- MCP (Agent API v1): `{"name": "create_work", "arguments": {"text": "<text>", "repo_root": "<repo_root>"}}`
- Terminal (Agent API v1): `agentos work create --text 'Add a dark mode toggle' --repo-root /srv/app --json`
- Web (Product API v1): `createWork` in `agentos/web/work-api.js`
- iOS (Agent API v1): `createProductWork` in `apps/ios/AgentOS/Screens/ConsumerViews.swift`

### `GET /work/{work_id}`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" "$AGENTOS_URL/api/agent/v1/work/{work_id}"`
- MCP (Agent API v1): `{"name": "show_work", "arguments": {"work_id": "<work_id>"}}`
- Terminal (Agent API v1): `agentos work show idea-01M3TCDWT3J85P2TP87V578XFS --json`
- Web (Product API v1): `getWork` in `agentos/web/work-api.js`
- iOS (Product API v1): `load` in `apps/ios/AgentOS/Screens/ConsumerViews.swift`

### `POST /work/{work_id}/handle`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" -X POST -H "Content-Type: application/json" -d '{"revision_digest": "<revision_digest>"}' "$AGENTOS_URL/api/agent/v1/work/{work_id}/handle"`
- MCP (Agent API v1): `{"name": "handle_work", "arguments": {"work_id": "<work_id>", "revision_digest": "<revision_digest>"}}`
- Terminal (Agent API v1): `agentos work decide idea-01M3TCDWT3J85P2TP87V578XFS --revision sha256:abc --json`
- Web (Product API v1): `handleWork` in `agentos/web/work-api.js`
- iOS (Product API v1): `handleProductWork` in `apps/ios/AgentOS/Screens/ConsumerViews.swift`

### `POST /work/{work_id}/revisions`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" -X POST -H "Content-Type: application/json" -d '{"base_revision_digest": "<base_revision_digest>", "content": "<content>"}' "$AGENTOS_URL/api/agent/v1/work/{work_id}/revisions"`
- MCP (Agent API v1): `{"name": "revise_work", "arguments": {"work_id": "<work_id>", "base_revision_digest": "<base_revision_digest>", "content": "<content>"}}`
- Terminal (Agent API v1): `agentos work revise idea-01M3TCDWT3J85P2TP87V578XFS --revision sha256:abc --content '{"title":"Dark mode"}' --json`
- Web (Product API v1): `reviseWork` in `agentos/web/work-api.js`
- iOS (Agent API v1): `reviseProductCanvas` in `apps/ios/AgentOS/Screens/ConsumerViews.swift`
- iOS (Agent API v1): `reviseProductNote` in `apps/ios/AgentOS/Screens/ConsumerViews.swift`

### `POST /work/{work_id}/suggestions/{suggestion_id}/accept`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" -X POST -H "Content-Type: application/json" -d @request.json "$AGENTOS_URL/api/agent/v1/work/{work_id}/suggestions/{suggestion_id}/accept"`
- Web (Product API v1): `acceptSuggestion` in `agentos/web/work-api.js`
- iOS (Agent API v1): `acceptProductSuggestion` in `apps/ios/AgentOS/Screens/ConsumerViews.swift`

### `POST /work/{work_id}/undo`

- Authenticated HTTP (Agent API v1): `curl -sS -H "Authorization: Bearer $AGENTOS_TOKEN" -X POST -H "Content-Type: application/json" -d @request.json "$AGENTOS_URL/api/agent/v1/work/{work_id}/undo"`
- Web (Product API v1): `undoWork` in `agentos/web/work-api.js`
- iOS (Agent API v1): `undoProductSuggestion` in `apps/ios/AgentOS/Screens/ConsumerViews.swift`

### `GET /work/{work_id}/visual-versions`

- Web (Product API v1): `listVisualVersions` in `agentos/web/work-api.js`

### `POST /work/{work_id}/visual-versions`

- Web (Product API v1): `captureVisualVersion` in `agentos/web/work-api.js`

### `POST /work/{work_id}/visual-versions/{visual_version_id}/known-good`

- Web (Product API v1): `markVisualVersionKnownGood` in `agentos/web/work-api.js`

### `POST /work/{work_id}/visual-versions/{visual_version_id}/restore`

- Web (Product API v1): `restoreVisualVersion` in `agentos/web/work-api.js`
