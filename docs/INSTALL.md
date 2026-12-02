# Install Agent OS

This guide takes a new operator from a clean host to a first verified result,
then covers updates, rollback and removal. Every step names the command to
run. `agentos setup check` tells you, at any point, what is still missing.

## Supported hosts

- macOS on Apple silicon runs the full local core.
- Linux runs the core from the container image `containers/core/Dockerfile`
  (the Fly core uses this image).
- Windows is not supported.

## Time

Setup effort and model time are different things.

- Setup: about 15 minutes on a supported host, not counting identity
  approvals in a browser or large dependency downloads.
- The first-result demo: under a second. It uses no model.
- A real Build: setup time plus the coding engine's own time, which is
  usually minutes and depends on the task.

## 1. Install the prerequisites

1. Python 3.12 or newer, and Git.
2. PostgreSQL 18. On macOS: `brew install postgresql@18`. On Linux: the PGDG
   `postgresql-18` package. The core image already has it.
3. The GitHub CLI, logged in: `gh auth login`. Agent OS opens draft pull
   requests through it and stores no GitHub token of its own.
4. At least one coding engine CLI, logged in with your own subscription:
   Claude Code (`claude`) or Codex (`codex`). Agent OS never asks for an API
   key.

## 2. Install Agent OS

```bash
git clone https://github.com/btmerr/agent-os-v1.git && cd agent-os-v1 && python3 -m venv .venv && . .venv/bin/activate && pip install -e '.[postgres]'
```

## 3. Check readiness

```bash
agentos setup check
```

Each line reads `ready`, `check` or `MISSING`. A missing line says exactly
what to do. The last lines say whether the host is ready for the demo, for
real Builds, or neither. `--json` prints the same report for scripts.

- `Coding engine login (claude)` and `Coding engine login (codex)` appear
  for each installed CLI and check whether it is logged in. Fix a missing
  login with `claude login` or `codex login`, respectively. If neither CLI
  is installed, the `Coding engine CLI` line asks you to install one.
  Each engine line also shows its billing route: the engine runs on your own
  subscription login, and Agent OS uses no API key.
- `PostgreSQL driver` checks for the Python package `psycopg`. If missing,
  run `pip install -e '.[postgres]'` in the Agent OS checkout with your
  virtual environment activated.

Real Builds require at least one logged-in coding engine, the PostgreSQL
driver, and the other Builds prerequisites. Engine login and the driver
are not needed for the demo.

### Resume provider onboarding

```bash
agentos setup resume
```

Provider onboarding is the GitHub CLI login plus at least one logged-in
coding engine (`claude` or `codex`). `setup resume` walks those steps in
that order and ends with one `Next:` line: the login or install command to
run, such as `gh auth login` or `claude login`. You run that command
yourself; Agent OS never starts a login and never stores credentials. Then
run `agentos setup resume` again.

Each step is saved the moment its check passes, in `setup-progress.json`
under the state root (`AGENTOS_STATE_ROOT`, by default
`~/.local/state/agent-os-v1`). The file holds only step names and
confirmation times, never tokens or command output, and it is replaced
atomically, so an interrupted run never leaves half a file. After an
interruption, `setup resume` lists the steps it remembers and checks every
one again with the same time-limited probes as `setup check`. If a login
expired, a CLI was removed, or a probe failed or timed out, that step shows
`REOPENED` and leaves the file until it passes again.

When GitHub and one engine are confirmed, it reports provider onboarding
complete and exits 0. That is not full Build readiness: run
`agentos setup check` for PostgreSQL, write containment and the rest. If
the progress file is unreadable or malformed, `setup resume` says so and
changes nothing; `agentos setup resume --reset` forgets it and checks every
step again. `--json` prints the same result for scripts.

## 4. See a first verified result

```bash
agentos setup demo
```

The demo builds a throwaway repository whose check fails, applies one small
change, and runs the check again. It shows the check failing before the
change and passing after it, with both commits and the diff digest as
evidence. It needs no credentials and no network, and it removes its
directory when it ends. Add `--keep` to keep the directory and its
`evidence.json`.

A real Build adds three things to this: a coding engine writes the change
inside write containment, a different engine reviews it, and delivery opens
a draft pull request.

## 5. Start the cockpit

```bash
agentos serve
```

Open http://127.0.0.1:4747 and queue your first idea. The worker and the
Brain start with it. Remote Fly workers and the hosted core are optional;
docs/OPERATIONS.md describes them.

## Update

On a host with continuous deploy installed
(`tools/install-continuous-deploy.py`), the deploy driver does all of this
for you. Otherwise, with the old `agentos serve` still running:

1. Export a checkpoint of the current state before pulling:
   `agentos checkpoint export ~/agent-os-before-update`. The directory must
   not exist yet. Keep it until you no longer need to roll back.
2. Pull the new code and reinstall: `git pull && pip install -e '.[postgres]'`.
3. Apply the new schema versions:
   `python3 -m agentos.storage.deploy_state --state-root ~/.local/state/agent-os-v1`.
   It reads the state root's own `postgres.json` and prints one JSON line:
   the applied `versions`, or an `error`. Versions already applied are
   skipped, so running it again is safe.
4. Restart `agentos serve`.

Schema changes are additive, so the state from before the update stays
readable.

## Roll back

1. Check out the previous release commit and reinstall:
   `git checkout <commit> && pip install -e '.[postgres]'`.
2. Restart `agentos serve`.
3. If the older code refuses to start with `storage.schema_version_mismatch`,
   the update already applied newer schema versions, so the data must go
   back too. Restore the checkpoint you exported before the update into an
   empty state root, then make it live:
   `agentos recover restore --checkpoint ~/agent-os-before-update --into <empty dir>`
   and `agentos recover activate --state-root <empty dir> --i-am-the-only-writer`.
   Then start `agentos serve` with `AGENTOS_STATE_ROOT=<empty dir>`. Work done
   after the checkpoint is not in it. See docs/OPERATIONS.md, "Linux core".

## Remove

Agent OS keeps its history. Removal archives it; history is never deleted.

1. Stop `agentos serve`. Uninstall refuses while anything listens on
   127.0.0.1:4747.
2. Run `agentos uninstall` to see the plan: the Agent OS LaunchAgents it
   will stop and remove, and where the state directory will be archived.
   Nothing changes yet.
3. Run `agentos uninstall --yes`. It boots out and deletes every Agent OS
   LaunchAgent in `~/Library/LaunchAgents` (continuous deploy, infra
   watchdog, front-door tripwire, analytics refresh, corpus refresh and
   factory report) and leaves every other LaunchAgent alone. You do not
   need the `tools/install-*.py` scripts for this. It then renames the state
   directory (by default `~/.local/state/agent-os-v1`) to a sibling
   `agent-os-v1.archive-<UTC timestamp>` and prints that path. Every file
   in it is kept byte for byte, and a sealed checkpoint inside still passes
   `agentos checkpoint verify <archive>/<checkpoint>` offline. If that
   archive path already exists, it refuses and changes nothing.
4. Delete the checkout and its `.venv` yourself if you no longer need them.
   Uninstall never deletes them or the archive.
