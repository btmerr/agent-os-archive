---
title: Log Codex in again on a Fly worker
when: Codex runs or planning turns fail with 401 token_revoked, or a launch canary fails with remote.canary_auth_failed
last_proven: 2026-11-07
---

# Log Codex in again on a Fly worker

Codex keeps a device login on each worker Machine's volume. Brian approves the
device code in his browser; the operator never sees or types a credential.
Claude workers use the app secret `CLAUDE_CODE_OAUTH_TOKEN` and need no login.

Known hosts: `fly-codex` is app `agentos-exec-codex`, Machine `00000000000003`;
`fly-codex-2` is app `agentos-exec-codex`, Machine `00000000000004`.

## Steps

1. Run `python3 tools/operator.py codex-login fly-codex --app agentos-exec-codex --machine 00000000000003`.
   It holds the host lease on the core so no run or idle sweep touches the
   Machine, starts the Machine, and runs `codex login --device-auth` in your
   terminal.
2. Send Brian the link `https://auth.openai.com/codex/device` and the one-time
   code it prints. The code expires in 15 minutes.
3. When it prints "Successfully logged in", the command releases the hold and
   requalifies the Codex pool on that host.
4. If the hold is refused, a run is using the host; try again when it ends.

## Verify

- The command prints `"released": true` from the requalify call.
- The next Codex run or canary on that host passes:
  `python3 tools/operator.py core-sql "select created_at, convert_from(payload,'UTF8')::jsonb->>'kind' from agentos.graph_nodes where type='Event' and convert_from(payload,'UTF8')::jsonb->>'host'='fly-codex' order by created_at desc limit 5"`.
