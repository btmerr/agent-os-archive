# Staged owner passkeys

These commands require native PostgreSQL and explicit host administration.
They stage identity authentication. They do not enable multi-user workspace
access, replace the existing owner access path, or finish migration.

## Initialize the first owner

Choose the existing human owner's principal UUID. The command verifies its
current workspace and project ownership. It never infers a person from a name
or email address. Use the installation's native configuration and private
administration DSN file. Create private output directories first.

```sh
agent-os auth init \
  --admin-dsn-file /private/path/admin.dsn \
  --owner-principal HUMAN_OWNER_UUID \
  --origin https://login.example.com \
  --rp-id example.com \
  --kit-output /private/offline/recovery-kit.json \
  --key-backup /private/separate/signing-key-backup.json
```

The origin and relying-party domain are fixed installation settings. The
command writes durable signing material before committing its database
references. Retrying the same command resumes its prepared state and preserves
the signing identity. It refuses to replace a missing committed signing key.

Store the recovery kit and signing-key backup offline, separately. The kit
contains the recovery secret and a signed installation journal checkpoint. It
does not contain the signing private key. The separate signing-key backup does.
Both outputs must be outside the online `auth` directory. The checkpoint proves
the recorded chain head; freshness requires an independently retained head.

The result contains a ten-minute, one-use enrollment URL. Treat the fragment as
a secret. Open it on the configured HTTPS origin. Exchange starts a five-minute
browser ceremony. The browser removes the fragment immediately and sends the
capability only in the request body. Save the ten recovery codes shown after
enrollment; they are shown once.

## Enable the optional authentication routes

`auth init` writes `<state root>/auth/request-connection.json`. This private
file contains a dedicated database role and request secrets. It never contains
the administration credential. Start the native server with
`--auth-connection-file /private/state/auth/request-connection.json` only when
the intended HTTPS ingress is configured.

The built-in server does not terminate TLS itself. An embedding may supply a
TLS socket. For a separate HTTPS terminator, explicitly add
`--auth-trusted-loopback-proxy` only when it connects over loopback and all
requests admitted through that listener are trusted as HTTPS ingress. Headers
such as `X-Forwarded-Proto` do not establish trust. Host and POST Origin must
match the configured origin exactly. Do not expose that plaintext listener.

The gateway accepts only its exact `/auth/*` pages and `/api/auth/*` routes.
It uses Secure, HttpOnly, SameSite=Strict, host-only cookies and bound CSRF
proof. Its database role cannot read workspace tables or grant authority;
catalog or role privilege drift rejects admission. Without the option, the
existing handler behavior stays in effect. A new auth cookie never creates
a legacy owner or project context.

The page supports sign-in, adding a passkey, sign-out and recovery-code
replacement. A recovery code grants only a short credential-replacement
session. Invitations, credential management settings, CLI device login,
native callbacks and governed workspace entry remain separate work.

## Recover the owner offline

```sh
agent-os auth recover \
  --admin-dsn-file /private/path/admin.dsn \
  --kit /private/offline/recovery-kit.json \
  --new-kit /private/offline/replacement-kit.json \
  --key-backup /private/separate/replacement-signing-key-backup.json
```

The replacement files are durable before the old kit is consumed. Recovery
revokes identity credentials and legacy bearer credentials, pauses identity
admission, and creates a restricted owner enrollment URL. Completing it does
not issue a normal session or remove the installation's recovery barrier.
This command does not stop workers or reconcile jobs and external effects.
Worker quiescence and restored-work reconciliation require the existing
recovery procedure before product access can reopen.

If the command committed but its response was lost, use the current replacement
kit with `auth recover --admin-dsn-file ... --kit ... --resume`. It resumes or
renews only the restricted enrollment link without rotating the kit again.
The consumed old kit cannot resume. To restore a missing signer, explicitly
add `--restore-signing-key /private/separate/signing-key-backup.json`; a
different signing identity is rejected.

Private host snapshots include the online `auth` directory. Keep its signer,
recovery verifier and request configuration with the matching database backup.
Restored state must pass identity history and role-layout verification.
Offline kits and separate signing backups still require separate custody.
