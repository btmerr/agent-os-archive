# MCP surface

Operational Mission/Decision values retain legacy IDs and add `{id,type,label}`
references. Admission uses `immediate`, `repo_capacity` (the optimistic
per-repo concurrency cap, AR-2), `writable_path_lease` (narrowed: protected
enforcement prefixes and empty writable_paths), `engine_capacity`, `engine_unhealthy`, and `repository_queue`,
plus provisional status, unique
position, durable wait information, reason, and optional holder reference.
Unhealthy engines expose the exact remediation in `reason`, retain repository
position and entered-at age, and do not invent a holder. Open Decisions add
nonnegative `age_seconds` and `age_label`; unanswered two-hour reminders and
mission-state overdue warnings are delivered once through durable receipts
(symbol: `MissionService.watchdog`).

`python3 -m agentos mcp` runs a Model Context Protocol server on stdin/stdout
that exposes the [Agent API](AGENT_API.md) to MCP clients.

## This layer holds no authority

The MCP server is a transport and nothing else. It does not import
`MissionService`, does not open the graph database, and makes no decision
about identity, approval, or mission state. Every tool call becomes exactly
one authenticated HTTP request to the Agent API, and every authority decision
stays behind that HTTP boundary where it already lives. If the API rejects a
call, the MCP server reports the rejection; it never works around it.

Consequences worth stating plainly:

- Tool arguments, including any `actor`, are transmitted byte-for-byte as
  supplied; this layer never substitutes, defaults, or rewrites them. `actor`
  itself is a deprecated compatibility input on the Agent API side: for every
  mutating route the recorded actor is the authenticated bearer principal's
  id, and a supplied `actor` can never override it. See
  [AGENT_API.md](AGENT_API.md#security-and-common-protocol).
- Responses pass through raw. Nothing is reshaped, filtered, or humanized.
- There is no retry, no cache, no connection pooling, and no generated
  `Idempotency-Key`. The API's idempotency stays caller-driven: send your own
  `Idempotency-Key`-bearing calls through the HTTP API if you need replay.

## Launching

```bash
AGENTOS_AGENT_TOKEN=<token> python3 -m agentos mcp
```

The subcommand is dispatched before local writer-handover checks, native
configuration selection, or service construction. An old primary can therefore
remain an HTTP client after handing its graph to the core. The local handover
marker does not choose the destination or change credentials: requests use
`AGENTOS_BASE_URL` and remain subject to the destination API's authorization.
Local service, worker, and state-writing commands remain fenced.
Configure it in an MCP client the way you
would any stdio server, for example:

```json
{
  "mcpServers": {
    "agent-os": {
      "command": "python3",
      "args": ["-m", "agentos", "mcp"],
      "env": {
        "AGENTOS_AGENT_TOKEN": "<token>",
        "AGENTOS_BASE_URL": "http://127.0.0.1:4747"
      }
    }
  }
}
```

## Environment

| Variable | Meaning | Default |
| --- | --- | --- |
| `AGENTOS_BASE_URL` | Base URL of the running Agent API server | `http://127.0.0.1:4747` |
| `AGENTOS_AGENT_TOKEN` | Sent as `Authorization: Bearer <token>` on every request | none — calls fail with a tool-call error |

The token must match the `AGENTOS_AGENT_TOKEN` of the server process; see
[AGENT_API.md](AGENT_API.md) for how the API evaluates it.

## Framing

Two stdio framings are accepted, sniffed per message:

- **`Content-Length`** — `Content-Length: N\r\n\r\n<body>`, LSP-style, as in
  the older MCP stdio draft.
- **Newline-delimited JSON** — one compact JSON message per line, the current
  stdio transport and what Claude Code writes.

Each reply uses the framing of the message it answers. Only framed JSON-RPC is
ever written to stdout; diagnostics and warnings go to stderr, because stdout
is the protocol channel.

## Handshake

`initialize` echoes the client's `protocolVersion` verbatim and returns
`serverInfo` `{"name": "agent-os", "version": …}` with a `{"tools": {}}`
capabilities object. `notifications/initialized` is consumed silently — like
any id-less message it produces no reply at all. `tools/list` returns the tool
descriptors and `tools/call` dispatches. Any other method returns JSON-RPC
error `-32601`. Only the tools capability is implemented: no resources,
prompts, sampling, roots, or progress notifications.

## Tools

Fifty-nine tools, each call mapping to exactly one Agent API request under
`/api/agent/v1`. Parentheses mark optional arguments.

| Tool | Arguments | Route |
| --- | --- | --- |
| `library_sources` | (`project_id`) | `GET /library/sources` |
| `capture_library_sources` | (`project_id`, `request_id`) | `POST /library/sources/refresh` |
| `save_library_snapshot` | `request_id`, `checkout`, `ref`, `name`, (`project_id`) | `POST /library/sources/snapshot` |
| `save_library_record` | `request_id`, `record_id`, (`project_id`) | `POST /library/sources/record` |
| `remove_library_snapshot` | `source_id`, (`project_id`) | `POST /library/sources/{source_id}/remove` |
| `library_material_history` | `material_id`, (`project_id`) | `GET /library/materials/{material_id}/history` |
| `library_import_status` | `upload_id`, (`project_id`) | `GET /library/imports/{upload_id}` |
| `library_import` | `action`, action-specific fields below, (`project_id`) | `POST /library/imports/{action}` |
| `library_materials` | (`q`, `project_id`, `source`, `category`, `state`, `work`, `collection`, `offset`) | `GET /library/materials` |
| `library_material` | `material_id`, `digest`, (`project_id`) | `GET /library/materials/{material_id}` |
| `library_sections` | (`q`, `include`, `offset`, `project_id`) | `GET /library/sections` |
| `library_section` | `section_id`, (`project_id`) | `GET /library/sections/{section_id}` |
| `attach_library_section` | `request_id`, `section_id`, `digest`, `target`, (`note`, `project_id`) | `POST /library/sections/attach` |
| `library_review_job` | `material_id`, (`scope`, `job_id`, `project_id`) | `GET /library/materials/{material_id}/agent-review` |
| `start_library_review` | `material_id`, `request_id`, `source_key`, `source_digest`, `scope_id`, `checkout`, (`project_id`) | `POST /library/materials/{material_id}/agent-review` |
| `cancel_library_review` | `material_id`, `scope_id`, `job_id`, (`project_id`) | `POST /library/materials/{material_id}/agent-review/cancel` |
| `list_roles` | — | `GET /roles` |
| `queue_idea` | `text`, `repo_root`, (`actor`), (`tags`) | `POST /backlog` |
| `list_queued_ideas` | — | `GET /backlog` |
| `accept_result` | `mission_id`, `result_digest` | `POST /missions/{mission_id}/accept-result` — owner-only confirmation; no merge or deploy |
| `plan_queued_idea` | `idea_id`, `engine`, (`execution_engine`, `review_engine`, `actor`, `role`) | `POST /backlog/{idea_id}/plan` |
| `retire_idea` | `idea_id`, `reason`, (`actor`) | `POST /backlog/{idea_id}/retire` |
| `submit_idea` | `text`, `repo_root`, `engine`, (`execution_engine`, `review_engine`, `actor`, `role`) | `POST /ideas` |
| `submit_spec` | `spec`, `repo_root`, (`execution_engine`, `review_engine`, `actor`, `role`, `origin_idea`) | `POST /specs` — complete owner spec to SPEC_READY, no Oracle turn |
| `reply` | `conversation_id`, `message`, (`actor`, `expected_conversation_id`, `amendments`) | `POST /conversations/{id}/reply` |
| `list_planning_jobs` | — | `GET /jobs` |
| `show_planning_job` | `job_id` | `GET /jobs/{job_id}` |
| `retry_planning_job` | `job_id` | `POST /jobs/{job_id}/retry` |
| `reconcile_planning_job` | `job_id`, `expected_version` | `POST /jobs/{job_id}/reconcile` |
| `dismiss_planning_job` | `job_id` | `POST /jobs/{job_id}/dismiss` |
| `list_missions` | (`limit`, `cursor`) | `GET /missions` — paginated summary envelope `{missions, integrity, pagination}`, not full detail |
| `show_mission` | `mission_id`, (`view`: `summary` default or `full`) | `GET /missions/{id}?view=summary` by default; plain HTTP requests still default to full detail |
| `mission_stream` | `mission_id`, (`limit`) | `GET /missions/{id}/stream` |
| `scoreboard` | — | `GET /scoreboard` |
| `evidence_pack` | `mission_id` | `GET /missions/{id}/evidence-pack` |
| `mission_replay` | `mission_id` | `GET /missions/{id}/replay` |
| `list_decisions` | — | `GET /decisions` |
| `approve_mission` | `mission_id`, `digest`, `base_commit`, (`actor`, `override_preflight`, `preflight_override_reason`) | `POST /missions/{id}/approve` |
| `start_run` | `mission_id` | `POST /missions/{id}/run` |
| `answer_decision` | `decision_id`, `choice`, (`note`, `actor`, `override_preflight`, `preflight_override_reason`) | `POST /decisions/{id}/answer` |
| `cancel_mission` | `mission_id`, (`superseded_by`), (`reason`) | `POST /missions/{id}/cancel` |
| `retry_run` | `mission_id` | `POST /missions/{id}/retry-run` |
| `retry_pipeline` | `mission_id` | `POST /missions/{id}/retry-pipeline` |
| `retry_delivery` | `mission_id` | `POST /missions/{id}/retry-delivery` |
| `poll_events` | (`since`) | `GET /events?since=` |
| `list_memories` | (`repo_root`), (`limit`) | `GET /memories` |
| `record_memory` | `statement`, `repo_root`, (`kind`, `detail`, `tags`, `slug`, `source_node_id`, `mission_id`, `supersedes`, `actor`) | `POST /memories` |
| `doctor` | — | `GET /doctor` |
| `artifact_impact` | `node_id` | `GET /nodes/{node_id}/impact` |
| `artifact_diff` | `node_id`, `against` | `GET /nodes/{node_id}/diff?against={against}` |
| `list_work` | (`limit`, `cursor`) | `GET /work` |
| `show_work` | `work_id` | `GET /work/{work_id}` |
| `create_work` | `text`, `repo_root`, (`tags`) | `POST /work` |
| `revise_work` | `work_id`, `base_revision_digest`, `content` | `POST /work/{work_id}/revisions` |
| `handle_work` | `work_id`, `revision_digest` | `POST /work/{work_id}/handle` |
| `list_builds` | (`limit`, `cursor`) | `GET /builds` |
| `show_build` | `mission_id` | `GET /builds/{mission_id}` |
| `explain_build` | `mission_id` | `GET /builds/{mission_id}/explanation` |
| `request_build_changes` | `mission_id` | `POST /builds/{mission_id}/review-feedback` |

`tools/list` gives every tool an `annotations` object. `GET` tools are
`readOnlyHint: true`, `destructiveHint: false`. `POST` tools are
`readOnlyHint: false`; `destructiveHint` is true for tools that cancel,
retire, remove, dismiss, approve, accept or answer (`cancel_mission`,
`cancel_library_review`, `retire_idea`, `remove_library_snapshot`,
`dismiss_planning_job`, `approve_mission`, `accept_result`, `answer_decision`,
and `library_import`, whose `cancel` action ends an upload) and false for tools
that only add a record or request. Every tool is `openWorldHint: false`: it
reaches only the Agent API.

The Work and Build tools are the product contract the web and iPhone
clients use, so an MCP client can create and revise Work, start it, follow
its Build and read why it is in its state without web-only steps. A
revision must name the digest it was based on; a stale one is refused.

`preflight_override_reason` is mandatory whenever `override_preflight` is true:
one trimmed, non-empty line, at most 240 characters. The service persists it
verbatim on the append-only Answer record.

`poll_events` inherits the API's long poll and its bounded page envelope. It
can take about 25 seconds to return an empty `events` array when no later Event
exists. Supply `pagination.next_cursor` as the next `since` value; explicit
`pagination.truncated`/`has_more` metadata says when another current page is
already available.

`doctor` returns the same captured `engine-capability.v1` table as both HTTP
doctor surfaces for codex, claude, grok, kimi, opencode, muse, and hermes. That table
is the authority shared by doctor, Fleet, routing, and admission. The legacy
`engine_auth` rows are derived compatibility projections: `ready` means the
capability record is admission-eligible, not that a separate authentication
probe declared the engine ready. Stale authentication observations refresh
asynchronously and can affect only a later capability derivation. Records may
include a bounded, secret-scrubbed canary error containing ordinary provider
stderr or a path; they never expose credentials, tokens, environment values,
argv, full stdout, or unbounded provider output.

`cancel_mission` preserves ordinary cancellation behavior in its existing
eligible states. A mission in `DRAFT_READY` instead requires `superseded_by`:
either an existing Mission ID or an absolute
`https://github.com/{owner}/{repo}/pull/{number}` URL. Missing or malformed
references are rejected with stable `supersession.reference_required` or
`supersession.reference_invalid` service codes and append nothing. A valid
close-out keeps raw lifecycle `state: CANCELLED`, records the normalized
reference in its immutable transition event, and projects
`displayed_state: SUPERSEDED`.

A mission in `FAILED`, `RECOVERY_REQUIRED`, or `RECOMPOSE_BLOCKED` requires `reason` as a
non-blank string and may include `superseded_by` under the same Mission-ID or
absolute GitHub pull-request URL rules. The service rejects self-reference and
Mission-lineage cycles before appending, trims the reason, returns it as
`blocked_reason`, records the normalized reference, and projects a referenced
close-out as `displayed_state: SUPERSEDED`. A Mission reference creates the
existing successor-to-predecessor `supersedes` edge; a pull-request URL does
not. A missing, non-string, or whitespace-only reason is rejected with stable
service code `cancel.reason_required` and appends nothing.

For `RECOMPOSE_BLOCKED`, `retry_pipeline` requests at most one fresh composition
attempt for the unchanged, clean candidate at its independently reviewed HEAD,
with still-valid recorded verification receipts. It uses the existing workflow
version check, delivery lock, and delivery authority. It does not rerun candidate
verification or independent review. Failure parks the mission again; polling,
mission reads, and hints never retry it automatically. A further attempt needs a
new explicit request.

Changed or dirty candidates are refused with `retry.recompose_candidate_changed`;
missing or unverifiable candidates use `recovery.action_ineligible`. Both include
a concrete `recovery_hint` in the error detail.
The candidate and evidence stay preserved; a superseding mission is required
instead of re-verifying changed content in the blocked mission. The shared
mission payload recommends `retry_pipeline` only when eligible and `cancel`
otherwise. `cancel` maps to the existing `cancel_mission` tool with a non-blank
`reason`, optionally `superseded_by`; it remains available when retry is refused.

Stuck-mission close-out synchronously appends one `withdrawn` Answer containing
the close-out reason for every unanswered Decision targeting the mission.
Restart-safe repetition retires cards left open by partial completion without
duplicating the cancellation transition, lineage edge, or any existing Answer.
Other eligible states remain compatible and do not require either optional
field.

Merged missions are not cancellations: merge finalization records canonical
`state: MERGED`, and `show_mission` projects `displayed_state: MERGED`.
Historical missions merged before canonical `MERGED` was introduced remain
canonically `CANCELLED` with a merge Receipt and display as `MERGED`. The graph
is append-only, so MCP clients must tolerate that permanent legacy tail rather
than interpreting its receipt-backed `CANCELLED` state as a new cancellation.

The two memory tools read and write the durable facts Agent OS records from
mission failures and answered decisions; both return raw Memory node JSON.
`list_memories` never returns a superseded memory, and `record_memory` has no
counterpart that edits or deletes one — pass a stale memory's id as
`supersedes` to correct it.

`tags` is an array of strings. Queue, list, and retirement return raw Idea
node JSON. `retire_idea` requires a non-blank reason and appends a retired
Idea head linked to the prior lifecycle head by `supersedes`; it never edits
or deletes an artifact. `submit_spec` accepts an optional string
`origin_idea` naming any revision in an existing queued Idea lifecycle. The
Agent API atomically resolves and claims its current revision, carries the
canonical Work binding into the Mission, and retires that lifecycle after a
successful merge; omission keeps the synthetic owner-spec Idea path. Invalid,
retired, or live-claimed references fail without graph residue. The planning-job tools return durable job acknowledgements; inspect them with
`show_planning_job`, use `retry_planning_job` to replay stored input after a
retryable terminal error, and use `dismiss_planning_job` only for failures whose
projection has `dismiss_available: true`. Those are exactly
`queued_idea.not_found` and `queued_idea.already_planned`; their projections have
`retry_available: false`. Dismissal removes the job from lists immediately, and
undisposed eligible failures expire from lists at 24 hours after `finished_at`.
Neither behavior deletes the durable job, stored request, attempt history, error,
or individually addressable detail. Other errors remain retryable under existing
rules and dismissal returns the Agent API's conflict error. Queue does not invoke an Oracle, while plan does
asynchronously. As with every tool, each call validates its schema and performs exactly
one bearer-authenticated request; MCP does not add an actor or idempotency key.

`request_build_changes` sends the Build's open review threads to its planning
conversation as change requests; each thread is sent once per candidate, so a
repeat reports it under `already_sent` instead of sending it again.

`answer_decision` takes an optional `note` that travels with the choice, such
as what to change when the choice is `revise`. The API refuses a note the
decision does not accept and leaves the decision open.

## Results and errors

On success the tool result's text content is the API's response body exactly as
received — raw JSON, unmodified.

A failure becomes an MCP tool-call error: an `isError: true` result whose text
carries the API's machine `error` code and `detail` verbatim, prefixed with the
HTTP status. A 409 looks like:

```text
Agent API error: HTTP 409 service_conflict: mission is not RUNNING
```

The same shape covers `401 unauthorized`, `503 agent_api_disabled`, `404
not_found`, and the rest of the codes listed in
[AGENT_API.md](AGENT_API.md). A missing `AGENTOS_AGENT_TOKEN`, a missing
required argument, an unknown tool name, and an unreachable server are also
reported as tool-call errors — never as a crash or a traceback on stdout.

## Library review tools

`library_sources` reports current source coverage and registered checkout
choices. `capture_library_sources` explicitly retains approved versions.
`save_library_snapshot` pins a ref from a registered checkout; later branch
movement does not change it. `remove_library_snapshot` revokes the source but
does not erase evidence. `save_library_record` retains a visible supported work
record. `library_material_history` reads retained versions and review snapshots.
All commands use the existing selected project and authenticated bearer identity.
The API enforces owner authority for source changes and imports.

`library_import` sends exactly one explicit action per call:

- `begin`: supply `request_id` (UUID), `name` (basename), `size` (bytes), and
  `digest` (SHA-256). The result includes `upload_id` and the chunk size.
- `chunk`: supply `upload_id`, zero-based `index`, and `data_base64`. Chunks are
  256 KiB except the final chunk. Only explicit supplied bytes are sent.
- `complete` or `cancel`: supply only `upload_id` besides `action` and optional
  `project_id`. Completion verifies every chunk and the full digest.

The server rejects missing or unrelated action fields. Originals are limited
to 16 MiB. `library_import_status` reports received indexes to resume an upload.
The transport never reads a local file, expands a path, invents owner identity,
or generates an HTTP idempotency header. Stable operation request IDs and chunk
identities provide server-side recovery; explicit HTTP callers can also use
the standard `Idempotency-Key` header. Original binary downloads use the browser
attachment route rather than the MCP JSON transport. Imports and captures do
not create backlog work or approve execution.

`library_materials` searches authorized configured sources. `library_material`
reads a material using its exact listed digest. `library_review_job` returns
available scope IDs, registered repository choices, and the retained proposal.
`start_library_review` accepts a UUID request ID plus those exact bindings and
uses the configured Claude subscription transport without tools. `cancel_library_review`
fences its result and stops the active provider when its cancellation is observed.
All five support the existing `project_id` selector. Starting or cancelling
requires project write authority; neither operation saves a human disposition,
creates an Idea, or supplies execution authority. Source text is untrusted data.
Only the owner-confirmed browser Save review records a human assessment.

## Library sections

`library_sections` searches exact sections of authorized Library sources. Each
result shows its source path, section heading, modified date, `fetched` and
reverify dates, `corpus_status`, and whether a newer source supersedes it.
Superseded sections and sections with invalid corpus frontmatter are hidden by
default; pass `include=superseded` for only those or `include=all` for every
section. `library_section` reads one section and its current digest.
`attach_library_section` is owner-only. It records the exact section digest and
text as a cited reference on an existing Idea, Work conversation, or Build. It
refuses a changed digest, and it does not change or start that work. When the
section later changes, `GET /library/work-references` reports the attached copy
as `changed`; it never updates the copy. Section text is untrusted evidence and
is never added to a prompt automatically.

## Execution roles

`list_roles` is authoritative discovery. Omit `role` to use `implementer`;
the selectable alternatives are `docs-upkeep`, `infosec`, and `compliance`.
`reviewer` is reserved for the independent gate and is rejected for planning.

## Phase engines

`engine` remains the planning engine for compatibility. The optional execution
and review fields accept an engine ID or `auto`; automatic execution uses the
cost/risk policy and automatic review uses independent order. Eligibility,
stored retry, fallback, and digest semantics are the Agent API's because MCP
forwards one request without adding authority.
Automatic executor availability is adapter-only. An unavailable recommendation
is recorded as `auto_fallback` with a reason naming it and the chosen adapter,
never as an explicit override.
