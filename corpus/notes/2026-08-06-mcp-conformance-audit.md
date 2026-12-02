# MCP conformance audit — `agentos/mcp.py` + `tools/mcpcall.py` vs. MCP 2026-07-28 (stateless core)

Research idea `01KZCG18AETVWYH5AC0PTD7ZEZ`, **audit half only**. This note is
read-only: it changes no code. It records every divergence between the two
files that carry our Model Context Protocol implementation —

- `agentos/mcp.py` — the stdio JSON-RPC transport / server (640 lines), and
- `tools/mcpcall.py` — the one-shot client the whole repo uses
  (`python3 tools/mcpcall.py TOOL '<json>'`)

— and the FINAL MCP **2026-07-28 "stateless"** revision, then lays out a
sequenced upgrade plan sized to Agent OS mission envelopes (≤6 writable files,
≤1200 diff lines, one deliverable class per mission).

## What "stateless" changes at the spec level (the axes this audit walks)

The 2026-07-28 revision is a deliberate move away from the session-oriented
`2025-06-18` shape toward a stateless request/response core. The axes the
mission enumerates, and that structure the table below:

1. **Per-request protocol version.** The negotiated version is no longer a
   one-time handshake result held for a connection; each request carries the
   protocol version it is written against, and the server answers in kind.
2. **`server/discover` replacing `initialize`.** The lifecycle `initialize`
   / `notifications/initialized` handshake is retired in favor of a stateless
   `server/discover` that returns server identity + capabilities + tool
   descriptors without establishing a session.
3. **`Mcp-Session-Id` removal.** The Streamable-HTTP session header that bound
   a client to a server-side session is gone; the stateless core carries no
   session identity between requests.
4. **`InputRequiredResult`.** A tool may return a typed "input required"
   result requesting additional structured input, rather than only a final
   `content`/`isError` result.
5. **Tasks as a reverse-DNS extension.** Long-running work is modeled as a
   Tasks extension namespaced under reverse-DNS (e.g. `io.modelcontextprotocol.tasks/*`),
   not as ad-hoc server methods.
6. **Auth CIMD direction.** Authorization moves toward Client-ID Metadata
   Documents (CIMD) / OAuth-style client metadata discovery as the sanctioned
   direction for authenticated transports.
7. **Roots / Sampling / Logging deprecation clock.** The Roots, Sampling, and
   Logging capabilities are on a deprecation clock in this revision.

Our implementation is a **stdio-only, tools-only, authority-free HTTP
forwarder**. That posture (documented at `docs/MCP.md:18-39` and
`agentos/mcp.py:1-10`) means several spec axes are *not applicable* rather than
*violated* — the audit marks those explicitly so the upgrade plan does not
spend envelope on work that does not serve our single transport.

## Divergence table

Classification legend:

- **breaking** — a client written to 2026-07-28 will fail to interoperate, or
  we will reject / mishandle a conforming client.
- **compat** — we still function against current clients, but we advertise or
  assume the old shape; forward-looking clients get a degraded/legacy path.
- **cosmetic** — naming, documentation, or capability-advertisement drift with
  no functional interop consequence today.

| # | Axis (spec section) | Our location | What we do today | What 2026-07-28 requires | Class |
|---|---|---|---|---|---|
| 1 | Lifecycle: `initialize` handshake (§ Lifecycle / Base Protocol) | `agentos/mcp.py:585-593` (`handle`, `initialize` branch); `agentos/mcp.py:583` swallows `notifications/initialized` | We implement the `2025-06-18` `initialize` request + `notifications/initialized` notification and hold no session. | `initialize`/`initialized` retired; a stateless `server/discover` returns identity + capabilities + tools with no session establishment. | **breaking** |
| 2 | `server/discover` method (§ Discovery) | `agentos/mcp.py:594-595` (`tools/list`); `agentos/mcp.py:396-402` (`tool_descriptors`) | Discovery is split across `initialize` (capabilities/serverInfo) + `tools/list` (descriptors). No `server/discover` method exists; unknown methods return `-32601` at `agentos/mcp.py:609`. | A single `server/discover` returns `serverInfo`, `capabilities`, and the tool descriptors in one stateless call. | **breaking** |
| 3 | Per-request protocol version (§ Base Protocol / versioning) | `agentos/mcp.py:24` (`DEFAULT_PROTOCOL_VERSION = "2025-06-18"`); `agentos/mcp.py:588-590` echoes it once at `initialize`; `tools/mcpcall.py:38` client pins `"protocolVersion": "2025-06-18"` in the `initialize` params only | Protocol version is negotiated exactly once, at `initialize`, and never re-read or re-asserted per request. `tools/call` at `agentos/mcp.py:596-608` carries no version. | Each request declares the protocol version it is authored against; the server responds under that version. Default constant must advance to `2026-07-28`. | **breaking** |
| 4 | `Mcp-Session-Id` header removal (§ Streamable HTTP transport) | `agentos/mcp.py:517-555` (framing: `Content-Length` + newline-delimited stdio only); no HTTP transport in this module | We ship **stdio only** — no Streamable HTTP transport, so we never send or require `Mcp-Session-Id`. | Streamable-HTTP session header removed. For a stdio-only server this is **N/A by construction** — recorded so the upgrade plan does not implement it. | **cosmetic** (N/A for stdio; would be **breaking** only if/when an HTTP transport is added) |
| 5 | `InputRequiredResult` (§ Tools / result types) | `agentos/mcp.py:570-574` (`_text_result`); `agentos/mcp.py:596-608` (`tools/call` only ever returns `content`/`isError`) | Every tool result is a terminal `{content:[{type:"text",...}]}` with optional `isError`. We never emit an input-required result, and every argument is validated up front at `agentos/mcp.py:423-443`. | Tools may return a typed `InputRequiredResult` asking for further structured input. | **compat** (we never *need* it — all inputs are known at call time — but the result-type union is out of date if a downstream tool ever wants interactive input) |
| 6 | Tasks as reverse-DNS extension (§ Extensions / Tasks) | Absent — grep for `task`/`server/discover`/reverse-DNS in `agentos/mcp.py` finds nothing; long polls are ordinary tools (`poll_events` at `agentos/mcp.py:326-335`, `mission_stream` at `agentos/mcp.py:210-220`) | Long-running mission work is surfaced as normal synchronous tool calls returning the API's current snapshot; there is no MCP Tasks object. | Long-running operations SHOULD use the reverse-DNS Tasks extension so clients can poll task status uniformly. | **compat** (interop-safe; we forgo a standardized long-op surface that our mission model is a natural fit for) |
| 7 | Auth: CIMD direction (§ Authorization) | `agentos/mcp.py:417-421` + `agentos/mcp.py:458` (static `Authorization: Bearer <AGENTOS_AGENT_TOKEN>`); `tools/mcpcall.py:27-30` loads the same token from env/file | Auth is a single static bearer token forwarded on every HTTP call to the Agent API. No OAuth, no client-metadata discovery. This is loopback-scoped (`DEFAULT_BASE_URL = http://127.0.0.1:4747`). | Authenticated transports move toward CIMD / OAuth client-metadata discovery. | **cosmetic** for our loopback single-tenant deployment (auth is between MCP transport and *our own* API, not between an external client and us); would become **compat/breaking** only if the MCP server itself is ever exposed to third-party MCP clients over a network |
| 8 | Roots / Sampling / Logging deprecation (§ Client & Server capabilities) | `agentos/mcp.py:591` advertises only `"capabilities": {"tools": {}}`; `docs/MCP.md:96` states "no resources, prompts, sampling, roots, or progress notifications" | We implement none of Roots, Sampling, or Logging and advertise none. | These capabilities are on a deprecation clock; not implementing them is aligned with the direction. | **cosmetic** (already conformant by omission; recorded so no upgrade work is spent here) |
| 9 | Capability advertisement shape (§ Capabilities, follows from #2) | `agentos/mcp.py:591` `{"tools": {}}` returned inside the `initialize` result | Capabilities are advertised, but via the `server/discover` result, not an `initialize` result. | The `{"tools": {}}` object shape is broadly stable; its delivery vehicle changes with #2. | **compat** (shape survives; wrapper method changes) |
| 10 | Client-side handshake pinning (§ Discovery / versioning, client side) | `tools/mcpcall.py:36-44` sends the fixed three-message `initialize` → `notifications/initialized` → `tools/call` sequence with `protocolVersion: 2025-06-18` | The one-shot client is hard-wired to the retired handshake and version string. | Client must issue `server/discover` (if it needs discovery) and carry `2026-07-28` per request; the `notifications/initialized` frame at `tools/mcpcall.py:40-41` disappears with the lifecycle. | **breaking** (client will not interoperate with a 2026-07-28-only server; today it only talks to *our* server, so the break is latent until #1–#3 land server-side) |
| 11 | Framing vs. transport spec (§ stdio transport) | `agentos/mcp.py:517-555`, documented `docs/MCP.md:75-86` | We sniff and answer in both LSP-style `Content-Length` framing and newline-delimited JSON. | 2026-07-28 stdio transport is newline-delimited JSON; the `Content-Length` draft framing is legacy. | **cosmetic** (accepting the legacy framing is a superset — harmless, but the `Content-Length` path at `agentos/mcp.py:537-544` is dead weight against a current-spec client and our own client at `tools/mcpcall.py:32-34` still *emits* `Content-Length`) |

### Notes on the "N/A" rows

Rows 4, 7, and 8 are recorded so the plan is honest about scope. They are
**not** conformance debt we must pay for our current single-transport,
loopback, tools-only deployment; they would re-open only if the MCP server is
ever exposed as a networked, multi-tenant, or long-op-bearing surface. The
mission asked for the full axis walk, so they appear rather than being silently
dropped — but the upgrade plan below deliberately does not schedule work for
them.

## Sequenced upgrade plan (envelope-sized missions)

Ordering rationale: the stateless core (**#1–#3, #10**) is one coupled change —
`initialize` → `server/discover`, single-shot → per-request version, and the
client that speaks to it must move in lockstep or the repo's own tooling
breaks. That is the only *breaking* cluster that actually affects us today, and
it is the release-blocking item. Everything after it is optional hardening or
alignment. Each mission below is scoped to ≤6 writable files / ≤1200 diff
lines / one deliverable class.

Because `tools/mcpcall.py` and `agentos/mcp.py` are the sole peers, and this
repo's automation (`python3 tools/mcpcall.py`, the MCP examples in AGENTS.md)
is the only live consumer, server and client must flip together — a compat
shim that keeps `initialize` alive is a stopgap and per repo policy needs a
mechanical sunset, so the plan prefers a **build → flip → delete** single unit
over a lingering dual-handshake.

### Mission A — stateless core: `server/discover` + per-request version (breaking; release-blocking)

- **Deliverable class:** protocol handler change (server + its one client, moved together).
- **Writable paths:** `agentos/mcp.py`, `tools/mcpcall.py`, `docs/MCP.md`,
  `tests/test_mcp.py` (or the existing MCP test module — confirm its path in
  writable_paths or the run dies on a path violation, per the docs-consistency
  gate), `corpus/notes/` (this note, for the sunset marker if a shim is used).
- **Change:**
  1. Add a `server/discover` method in `handle` (`agentos/mcp.py:577-609`)
     returning `{serverInfo, capabilities:{tools:{}}, tools: tool_descriptors()}`
     in one result.
  2. Advance `DEFAULT_PROTOCOL_VERSION` to `"2026-07-28"`
     (`agentos/mcp.py:24`) and read/echo the protocol version per request
     rather than once at `initialize`.
  3. Update the client (`tools/mcpcall.py:36-44`) to issue `server/discover`
     (only if it needs descriptors — the one-shot path may skip discovery and
     go straight to `tools/call`) and to carry `2026-07-28`; drop the
     `notifications/initialized` frame.
  4. Update `docs/MCP.md:88-96` ("Handshake") and `docs/MCP.md:75-86`
     ("Framing") to describe `server/discover` and the current stdio framing.
- **Sunset requirement:** if a transitional `initialize`-still-accepted shim is
  kept, land it WITH a test that goes red at the retirement date (per
  `AGENTS.md` engineering principles). Preferred: no shim — flip and delete the
  `initialize` branch in the same mission.
- **Verification:** MCP test module exercises `server/discover`, per-request
  version echo, and a full `tools/call` round-trip through `tools/mcpcall.py`;
  `tests/test_docs_consistency.py` stays green (MCP surface + doc table move
  together — see AGENTS.md docs-consistency gate).
- **Risk:** touches the transport every session's tooling depends on. Verify
  `python3 tools/mcpcall.py list_missions` end-to-end before merge.

### Mission B — drop legacy `Content-Length` framing (cosmetic; cleanup, do after A)

- **Deliverable class:** transport cleanup.
- **Writable paths:** `agentos/mcp.py`, `tools/mcpcall.py`, `docs/MCP.md`,
  MCP test module.
- **Change:** remove the `Content-Length` read path
  (`agentos/mcp.py:537-544`), the header write branch
  (`agentos/mcp.py:550-552`), and the client's `Content-Length` framing
  (`tools/mcpcall.py:32-34`), leaving newline-delimited JSON only; update
  `docs/MCP.md:75-86`.
- **Sunset requirement:** this IS the deletion half of a build→flip→delete; no
  new temporary path is introduced.
- **Risk:** low, but confirm no configured MCP client (e.g. an editor) still
  emits `Content-Length` before deleting the read path; if one does, this
  mission is deferred, not shrunk.

### Mission C — `InputRequiredResult` result-type support (compat; optional, only if a tool needs interactive input)

- **Deliverable class:** result-type union extension.
- **Writable paths:** `agentos/mcp.py`, `docs/MCP.md`, MCP test module.
- **Change:** teach `handle`/`_text_result` (`agentos/mcp.py:570-608`) to emit
  a typed input-required result when a forwarded API response signals it.
- **Gate to start:** do NOT build speculatively. Only schedule when an Agent
  API route actually returns an "input required" shape a tool must surface;
  today none do, so this stays queued behind a real requirement (avoid
  speculative abstraction, per AGENTS.md).

### Mission D — Tasks reverse-DNS extension for long-running mission work (compat; optional, larger)

- **Deliverable class:** MCP extension surface.
- **Writable paths:** `agentos/mcp.py`, `docs/MCP.md`, MCP test module, and
  likely a new small module for the Tasks method set (keep within 6 files).
- **Change:** expose mission long-ops (`poll_events`, `mission_stream`,
  running missions) under the reverse-DNS Tasks extension so conforming
  clients can poll task status uniformly instead of via bespoke tools.
- **Gate to start:** only if an external MCP client that consumes the Tasks
  extension becomes a real target. Our own `tools/mcpcall.py` does not need it.
  Scope-check against the envelope before starting; if it exceeds one
  deliverable class, split discovery-of-tasks from task-status-polling.

### Explicitly NOT scheduled

- **`Mcp-Session-Id` removal (#4):** N/A — stdio-only transport carries no
  session header. Re-open only if an HTTP transport is added.
- **Auth CIMD (#7):** N/A — auth is between our own transport and our own
  loopback API via a static bearer, not between an external client and us.
  Re-open only if the MCP server is exposed to third-party clients over a
  network.
- **Roots / Sampling / Logging (#8):** already conformant by omission; the
  deprecation clock aligns with our not implementing them. No work.

## Summary

- **One breaking cluster affects us today:** the stateless-core handshake
  (`server/discover` replacing `initialize`, per-request protocol version,
  and the client that must move with it) — **Mission A**, release-blocking.
- **One low-risk cleanup:** delete legacy `Content-Length` framing —
  **Mission B**.
- **Two requirement-gated optionals:** `InputRequiredResult` (**C**) and the
  reverse-DNS Tasks extension (**D**) — build only against a real consumer.
- **Three axes are N/A** for our stdio-only, loopback, tools-only deployment:
  `Mcp-Session-Id` removal, CIMD auth direction, and Roots/Sampling/Logging
  deprecation — recorded above so no envelope is spent on them.

No code was changed by this audit.
