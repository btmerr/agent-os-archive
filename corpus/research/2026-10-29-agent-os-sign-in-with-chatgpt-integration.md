---
title: Agent OS Sign in with ChatGPT integration specification (C07)
source: repo synthesis against commit 03c2ae634f5e55f886372131855afe17c9dc67f8 with corpus references linked inline
fetched: 2026-10-29
reverify: 30
topics: sign-in-with-chatgpt, eligibility, registration, customer-owned-connectors, consent, shared-allowance, planning
kind: research
corpus_status: current
applies: planning
---

# Sign in with ChatGPT for Agent OS

## Purpose

C07 stage 1 grants planning authority only. It changes no runtime authority, admission rule, policy key, provider connection or release control. The activation slices below are later missions with separate approval.

The origin is findings X001 (official ChatGPT sign-in and plan-use integration) and X002 (user-facing subscriptions, BYOK and local endpoint setup), and the section “What the announcement changes” in `corpus/research/2026-09-30-harness-competitive-review.md`. Related roadmap entries are E22, Install, readiness and first verified result (`01M3SYPPJBYHXYKZWWK8P87GQG`), and E23, Customer-owned connectors and hosted qualification (`01M3SYS40TEF87K9DDN0N4FTR5`), in `corpus/research/2026-09-30-agent-os-commercial-feature-catalog.md`.

The registration and connector contract follow the consent, credential and retention boundaries in `corpus/research/2026-10-25-agent-os-commercial-service-operations.md` (E30). Repository references use commit `03c2ae634f5e55f886372131855afe17c9dc67f8`. The fetched date records this synthesis, not a new official-page capture.

## Eligibility determination

The official rules captured on 2026-09-30 distinguish identity permission from model plan use. The self-service flow covers open-source/local apps; paid or remotely hosted products must request access. Plan use shares the user's existing allowance and creates no fresh pool. Apps may charge for their own software and infrastructure. These rules come from OA-directory, OA-quickstart, OA-limits and OA-plan-help in the harness review's primary references table, linked below.

Agent OS today offers a self-hosted local install from a private Git remote. The repository tree has no LICENSE file. Local execution alone does not establish the open-source self-service track. The hosted Fly core and E30 commercial service fall in the paid/hosted category. The paid/hosted access request is the applicable track today. Release of any ChatGPT connection is held until OpenAI grants access. Captured CLI tokens from the Codex login are never a workaround for registration or access approval.

The owner could open the local track by deciding to publish Agent OS under an open license. That decision would require a new eligibility review against the then-current terms; it would not approve the hosted category or remove this release hold by itself.

### Reverify before submission

The owner must recapture all four pages into the Library through `agentos/library_capture.py`, using `capture_page`, before submitting the request:

- OA-directory: https://learn.chatgpt.com/docs/sign-in-with-chatgpt.md
- OA-quickstart: https://developers.openai.com/siwc/quickstart.md
- OA-limits: https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations.md
- OA-plan-help: https://help.openai.com/en/articles/20001542-using-your-chatgpt-plan-in-other-apps-and-sites

Every protocol identifier in this document is **unverified until recapture**. This includes PKCE parameters, scope names, endpoints, callback forms, model identifiers, request fields, refresh semantics and provider error identifiers. The contract below specifies required behavior, not verified wire names. No endpoint, client identifier, scope string or exact hosted callback URI is assigned here.

## Registration materials

This is the draft access request. The owner must confirm the security contact and governed hosted origin before submission. No request is sent by this specification.

| Field | Draft value | Verification or owner action |
| --- | --- | --- |
| App name | Agent OS | Owner confirms submission name. |
| Description | Agent OS is a self-hosted-first developer tool for delegating bounded coding work, verifying candidate changes and recording owner decisions and audit evidence. A ChatGPT provider connection would let one principal use eligible models for Oracle planning and Brain conversation turns on the owner's trusted host. It would preserve workspace identity and require an explicit decision before any paid alternative is used. | Plan-use eligibility and permitted uses are unverified until recapture. |
| Category | Developer tool, self-hosted-first | Official category vocabulary is unverified until recapture. |
| Distribution model | Self-hosted install plus owner-operated hosted core; private repository today. The hosted core does not receive subscription credentials or execute subscription model calls. | Paid/hosted access request; eligibility is unverified until recapture. |
| Requested permissions | Identity; model plan use, requested and consented separately | Exact scopes and permission availability are unverified until recapture. |
| Redirect URIs | Local installs: loopback callback on http://127.0.0.1 with the approved port and callback path. Hosted core: callback at the owner-approved governed HTTPS origin. | Exact URIs, callback constraints and registration requirements are unverified until recapture. Owner supplies the governed origin; hosted callback must terminate authorization on the trusted host without retaining credentials in the core. |
| Data-handling statement | Token <redacted> resides in one owner-only mode 0600 file under the state root, following `agentos/runner/engine_credentials.py`. It never enters model context, argv, logs or flight-recorder bytes. Apply `engine_credentials.redact` and the redaction boundary in `agentos/flight_recorder.py` before emitting diagnostics or evidence. | Refresh material uses the same protected file; receipts contain no credential values. Provider handling terms are unverified until recapture. |
| Retention statement | Keep audit receipts indefinitely. Keep no token <redacted> after disconnect, including refresh material and in-memory copies. | Owner retains the indefinite audit policy; provider retention obligations are unverified until recapture. |
| Plan-use disclosure | Model use shares the user's existing ChatGPT allowance. At exhaustion, hold the run and request an explicit paid-route choice; no automatic billing fallback. | Eligible plans, allowance signals and reset rules are unverified until recapture. |
| Security contact | Repository owner, responsible for Agent OS security and this access request | Owner must supply and verify a monitored contact address in the submission. No public address is invented here. |
| Hold-release rule | Release is held until OpenAI grants access for the requested distribution and use. Registration submission alone does not lift the hold. | Access conditions are unverified until recapture; owner must retain the grant as release evidence. |

## Identity separation

Agent OS workspace identity stays in `agentos/principals.py`, `agentos/storage/identity.py` and the passkey path in `agentos/governance_webauthn.py`. A ChatGPT connection is a provider connection bound to one principal. It never authenticates an Agent OS session, never grants or changes a workspace role, and is never a login method for the cockpit or the agent API. All connection operations require the existing authenticated principal and workspace authorization. Provider identity claims cannot select a different workspace principal or bypass passkey-first governance.

## Connector contract

The connector must expose these states and transitions. All behaviors must be proved with replayed responses and fixtures, never live accounts, in contained verification. Protocol identifiers below remain unverified until recapture.

| State | Entry and permitted transitions |
| --- | --- |
| disconnected | No credential exists. Sign-in starts authorizing. |
| authorizing | One principal has a pending, expiring authorization attempt. Valid callback plus consent enters connected. Cancellation, timeout or invalid callback returns to disconnected and records a receipt without credentials. |
| connected | Approved consent and usable credentials exist. Expiry enters expired; allowance exhaustion enters exhausted; revocation enters revoked; disconnect enters disconnected. |
| expired | Model calls are held. Successful authorized refresh returns to connected; invalid-grant or unauthorized response enters revoked. Failed transient refresh stays expired; disconnect enters disconnected. |
| exhausted | Work is held with its checkpoint and allowance evidence. Confirmed allowance recovery returns to connected; revocation enters revoked; expiry enters expired; disconnect enters disconnected. An explicit paid-route decision uses a separate existing paid connection and does not relabel this connection as funded. |
| revoked | Model calls and stale-credential retries are forbidden. Remove unusable credential material. Reconnect starts authorizing; disconnect enters disconnected. |

| Behavior | Required result |
| --- | --- |
| Sign-in | Generate a PKCE code verifier and state nonce for one principal and authorization attempt. Show the consent screen before approval. Use the approved loopback or hosted callback; validate state, callback destination and attempt expiry, reject replay or mismatch, and consume the attempt once. Keep the verifier and authorization code out of receipts and model context. Hosted callback handling must preserve the trusted-host placement rule; if this cannot be qualified, keep that callback disabled. |
| Supported-model discovery | Cache the provider-supported model list with fetch time and freshness deadline. Display stale or unavailable discovery explicitly and refresh before admitting a model whose support cannot be established. Keep an explicit unsupported-capabilities list from the captured preview limits: streamed non-stored requests only; restricted hosted tools and request fields. Reject unsupported capabilities before dispatch. Exact models, fields and restricted tools are unverified until recapture; do not infer full API parity. |
| Consent | Record approved scopes, principal, timestamp and the discovered model list with freshness. Show identity and plan-use permissions separately, shared allowance and unsupported capabilities. A receipt binds the consent to this connection; it carries no credential value. |
| Cancellation | Abandoned authorization writes a cancellation receipt with authorization <redacted> and no token <redacted>. Invalidate the pending attempt, discard verifier and code material, and make late callbacks fail without storing credentials. |
| Token <redacted>, expiry and refresh | Keep access and refresh material in the single protected state-root file. Check expiry before dispatch; hold calls while expired. Serialize refresh and atomically replace the protected file on success. Transient failures hold the connection without losing work. Exact lifetime, refresh support and response fields are unverified until recapture; require fresh sign-in when refresh is unavailable. |
| Revocation detection | An invalid-grant or unauthorized response marks the connection revoked and never retries with the stale token. Clear unusable material and retain a redacted receipt. Exact error identifiers are unverified until recapture; do not confuse allowance exhaustion with revocation. |
| Disconnect | Remove token <redacted>, refresh material, pending attempts and memory caches; keep the receipt and retain audit indefinitely. Invalidate in-flight authorization so a late callback cannot reconnect. Subsequent calls fail closed. Provider-side revocation, if supported, follows recaptured terms; local removal must still complete if the provider is unavailable. |
| Reconnect | Require fresh consent, a new attempt and a new receipt bound to the same authorized principal. Do not resurrect prior credentials or silently reuse scopes. |
| Allowance exhaustion | Hold the run and retain work and its checkpoint. A Decision asks for the explicit paid route, identifying provider, payer and applicable spend consent, or waiting for allowance recovery. Work is never discarded and never silently switched. An unanswered or rejected paid-route choice keeps the run held. Recheck connection validity and allowance before resuming. |

## Placement rules

Subscription credentials stay on the owner's trusted host. They are never staged as Fly app secrets and never moved to hosted execution. The `ENGINE_SECRETS` mapping in `agentos/runner/engine_credentials.py` describes existing engine secret staging; this connection must not join that staging path. A hosted core may coordinate redacted status and decisions but may not hold credentials or proxy authenticated subscription requests.

Existing provider connections are untouched: the Codex CLI ChatGPT login detected in `agentos/engine_health.py`, the egress hosts in `agentos/runner/codex.py`, `agentos/routing_policy.json`, and the Claude subscription token <redacted> keep their existing behavior. C07 neither extracts Codex login material nor changes provider adapters or routing policy.

The connection may first serve Oracle planning turns and Brain conversation turns on the owner's host. It may not serve hosted execution workers. An owner approval of a hosted callback does not authorize hosted model use or credential relocation.

## Activation slices

The owner steps below are not missions:

1. Recapture the four official pages into the Library and verify protocol identifiers and applicable terms.
2. Confirm the registration fields and security contact, then submit the access request.
3. Maintain the release hold until OpenAI grants access. Record the grant and its distribution and use limits before authorizing release.

Each row is one later mission requiring its own approved scope. Each has a ceiling of 6 files and 1200 diff lines, including tests and manifests. The listed writable surfaces are the complete file budget; if a row cannot fit, split it into separately approved missions before implementation. No slice grants permission to submit, spend or release. Connection surfaces may be developed with fixtures behind the release hold.

| Slice | Depends on | Extends | Writable surfaces | Acceptance evidence | Owner authority required |
| --- | --- | --- | --- | --- | --- |
| Connector protocol and replayed-response transport | Official-page recapture; verified protocol contract | Credential-file and redaction patterns | `agentos/chatgpt_connector.py`, `tests/test_chatgpt_connector.py`, `tests/gate_manifest.json`, `agentos/architecture_modules.json`, `tests/test_architecture_contract.py` (module-count pin). 5 files; at most 1200 diff lines. | Replayed-response transport in `tests/test_chatgpt_connector.py` proves every state transition, callback rejection, consent receipt, cancellation, expiry, refresh, revocation, disconnect/reconnect and absence of credential bytes in evidence. Architecture and manifest checks pass. | Owner approval of protocol and credential placement; access grant before release or live use. |
| Connection JSON and page surfaces | Connector slice; existing workspace/passkey authorization | Server connection controls and redacted connector status | `agentos/chatgpt_connector.py`, `agentos/server.py`, `agentos/chatgpt_connection_page.py`, `tests/test_chatgpt_connector.py`, `tests/test_server.py`, `tests/test_chatgpt_connection_page.py`. 6 files; at most 1200 diff lines. | JSON and rendered-markup fixtures show scope, shared allowance, supported models and unsupported capabilities. Connect, cancel, disconnect and reconnect routes reject wrong principals, unauthenticated operations and stale attempts. Socket-free tests prove callbacks never persist hosted credentials. | Owner approval of connection routes and exact redirect origins; hosted callback requires placement proof; access grant before release. |
| Oracle and Brain model-use path and allowance-exhaustion Decision | Connector and surface slices; approved access and permitted model use | Owner-host Oracle/Brain transports and existing Decision/Answer flow | `agentos/chatgpt_connector.py`, `agentos/oracle/transport.py`, `agentos/brain_plane.py`, `tests/test_chatgpt_connector.py`, `tests/test_oracle_transport_schema_conformance.py`, `tests/test_brain_plane.py`. 6 files; at most 1200 diff lines. | Replayed Oracle and Brain turns reject hosted placement and unsupported capabilities. Exhaustion creates a Decision, preserves work, holds without an answer, and uses a paid connection only after an explicit authorized choice. Fixtures prove allowance recovery and revoked-connection rejection. | Owner approval of model routing and the exhaustion Decision contract; separate consent for any spend; no weakening of existing provider boundaries. |

## Owner decisions reserved

The owner reserves open-source publication and license selection, submitting the access request, any spend, customer outreach, public release and broader access. Any weakening of passkey-first governance, isolated workspaces, customer-controlled credentials or indefinite audit retention also requires a separate owner decision. This specification makes none of those decisions.
