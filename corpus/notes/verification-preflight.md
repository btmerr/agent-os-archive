# Verification preflight

Status: **retired implementation note; feature delivered**

Current behavior lives in `agentos/verification_preflight.py`, policy, tests,
and the server/API contracts. The design notes below are historical.

A verification command that cannot run, or that passes because its tool is
missing, is worse than no verification at all: it produces a green Evidence
node while proving nothing. The Oracle preamble has always said so in prose.
`agentos/verification_preflight.py` makes it mechanical at approval time.

## What is checked

`preflight_verification(commands)` takes the mission's `verification_commands`
(a list of argv lists) and returns findings, blocking first. Each finding
carries a stable `code`, a `severity` of `blocking` or `warning`, the offending
`command_index`, and a message naming the specific command and binary.

| code | severity | what it means |
| --- | --- | --- |
| `binary_not_found` | blocking | the executable does not resolve on this host under the runner's PATH; the command would exit 127 |
| `vacuous_negation` | blocking | the script negates a command that does not resolve — the absent tool exits 127, the negation turns that into a pass |
| `vacuous_command` | blocking | the command's whole effect is `echo` / `true` / `:` (directly, or as an `sh -c` script that reduces to them) |
| `empty_command` | blocking | an empty argv list |
| `browser_environment` | blocking | the command explicitly launches Chrome/Chromium, Safari, Playwright, or Puppeteer tooling, which cannot run as sandboxed verification |
| `negated_check` | warning | a negation of a tool that *does* resolve: legitimate, but it also passes if the tool ever disappears |
| `shell_parse_failed` | warning | the `sh -c` script could not be lexed, so it was not checked |

Commands whose executable is `sh`, `bash`, `zsh`, or `dash` with a `-c`
argument are unwrapped: the script string is lexed with `shlex`, split on `;`,
`&&`, `||`, and `|`, and each segment's head is resolved the same way. So
`sh -c 'rg pattern file'` is caught when `rg` is absent even though `argv[0]`
is merely `sh`. Shell builtins and keywords (`cd`, `test`, `[`, `if`, `set`,
`export`, …) are present by definition and are never reported as missing
binaries; leading `VAR=value` assignments are stripped so the real head is
found.

Browser detection covers direct executable heads, launchers inside supported
shell strings, macOS `open -a <browser>` commands, Python module execution such
as `python3 -m playwright`, JavaScript package runners such as `npx playwright`
or `npm exec puppeteer`, and explicit Node package entry points. It deliberately
does not inspect arbitrary script contents to infer a browser dependency.

Browser proof scripts belong in the mission's delivered files. They are run
after delivery by the supervising operator or an authorized external harness,
where the GUI/browser environment is available. They must never appear in
`verification_commands`; preflight does not run them or attach their artifacts.

This is heuristic `shlex` splitting on purpose. A real shell grammar is not
worth a parser or a dependency here. The heuristic errs in both directions: it
misses things a real parser would catch (command substitution, redirections,
constructs it cannot lex), and it can also reject wrongly — a shell function, an
alias, or exotic syntax whose head token is not a real binary reads to it as a
missing binary. That second failure mode is exactly why the override below
exists.

## Why the runner's PATH, not the ambient one

Binaries resolve with `shutil.which` against the exact `PATH` in `SAFE_ENV`
(imported from `agentos/runner/verify.py`, never duplicated). `VerificationRunner`
executes with that env and `shell=False`, so that PATH — not the PATH of
whatever process happens to call `approve()` — decides whether the command can
run. A cockpit served from a shell with `~/.local/bin` or a homebrew keg on
PATH would otherwise green-light commands the runner cannot execute.

Preflight never executes a verification command. It is static analysis plus
binary resolution; running the commands at approval time would mutate the repo
and defeat the point.

## Where it runs

- `Planner._advance` attaches the findings to the Decision payload
  (`verification_preflight`) so they travel with the approval prompt.
- `MissionService.show()` recomputes them (`preflight`) and the cockpit renders
  them above the "Scope, limits, verification" block, so a blocking problem is
  visible before the approve button is pressed.
- `MissionService.approve()` recomputes them again and raises
  `approve.verification_preflight_failed` when any is blocking, leaving the
  mission at SPEC_READY.

Findings are recomputed rather than trusted from the Decision because the
answer depends on this host right now: a tool installed or removed between
proposal and approval changes it.

## Repo-root-gated findings

When `repo_root` is given, preflight also checks the mission's
`writable_paths` against the repository itself:

- `unregistered_test_lane` (blocking) — a writable `tests/test_*.py`
  module the deploy gate cannot see (`tools/test_gate.py` not writable,
  module not registered).
- `proof_digest_invalidation` (blocking) — a writable path covers sources
  pinned byte-for-byte by the simulator-proof manifest's `source_digest`.
- `pinned_surface_overlap` (warning) — a writable path touches a surface a
  literal drift-gate suite pins, without that suite writable.
- `unpaid_slopcheck_toll` (warning) — a writable path covers or is covered
  by a slopcheck-ratcheted hotspot (the tracked set is the
  `tools/slopcheck_baselines.json` `hotspots` dict keys, never a hardcoded
  list) or adds/modifies a `tests/*.py` module, without the baselines file
  itself writable. Hotspot churn risks `loc`/`high_cc_functions`/
  `high_cc_mass`; test churn risks `near_clone_lines`. A change that moves
  one of these measures without re-recording it reds `LiveBaselinesTest`
  at the deploy gate after merge, so the message names the measures at
  risk and tells the author to add `tools/slopcheck_baselines.json` to
  `writable_paths` and re-record in the same change. Like the sibling
  checks it is silent when the file is absent or unparseable (foreign
  repository).

## Why the override exists, and is recorded

The gate is a heuristic over an open-ended space of shell commands. A wrong
rejection must not be able to wedge a legitimate mission, so `approve()` takes
`override_preflight: bool = False` — threaded through the HTTP endpoints, the
MCP `approve_mission` tool, and `agentos approve --override-preflight`.

The override is deliberately explicit and deliberately recorded: the Answer
node carries both `preflight_override` and the full `preflight_findings`. If a
mission later delivers on the strength of a green verification that preflight
had flagged, the graph says who overrode what, and when.
# Human override reason

An operator may override a blocking preflight only by setting
`override_preflight: true` and supplying `preflight_override_reason`. The reason
must be one trimmed, non-empty line of at most 240 characters. Agent OS records
the accepted text verbatim beside `preflight_override` and the findings on the
immutable Answer. A blank, multiline, padded, or longer reason is rejected.

## Candidate-stage achieved-reality claims

After the changed-file manifest binds the base and candidate commits, the
candidate gate examines only added lines in `docs/**/*.md`. The case-insensitive
trigger vocabulary is `shipped`, `renders`, `implemented`,
`proof complete`, and `delivered`. Fenced and inline code are masked before the
scan. Unchanged historical prose is not relinted, while a new line added inside
an existing paragraph is in scope.

A triggering statement or its surrounding Markdown paragraph must contain one
of these citations:

- a repository-relative `path/to/file.ext:LINE`, where the file and positive
  line number exist in the candidate Git tree; or
- an explicitly labelled `symbol: SymbolName` or
  `code-symbol: Namespace.SymbolName`, optionally backtick-quoted, whose
  declaration occurs in candidate-head source.

Git object reads bind both prose and targets to the exact candidate head. A
missing file, stale line number, absent declaration, malformed citation, Git
failure, timeout, or inconsistent diff observation yields a blocking finding.
The stable finding codes are `ungrounded_delivered_claim` and
`doc_claim_inspection_failed`; each finding records `phrase`, Markdown `path`,
claim `line`, and an actionable `message`. The service records the findings in
a `verification.claims_failed` event and enters the ordinary verification
failure/fix path before constructing the command runner or contacting a
reviewer (`agentos/service.py:2156`).

Intent wording is exempt only when `planned`, `proposed`, or `will` frames the
trigger before it occurs. An achieved pivot such as “planned, but now
`shipped`” remains subject to citation. The policy deliberately proves target
existence, not whether the cited code semantically substantiates the prose.
Its Markdown handling is heuristic: blank-line paragraphs, simple backtick or
tilde fences, and non-nested inline backticks are recognized; no Markdown or
language parser is introduced.

## Cockpit rendered-field contract

`tests/test_render_fields.py` extracts literal dot access, optional chaining,
string-key access, nested access, and local aliases from the decision, active
mission, history, and full-mission render contexts. Each context is compared
with fixtures obtained by calling its specific live producer:
`MissionService.open_decisions()`, `list_missions()`, `history()`, or `show()`.
The fixtures cover ordinary and ceiling-amendment decisions (including
`original_limits` and `proposed_limits`), merge-blocked decisions, active and
history list rows, and full mission detail. A field cannot borrow validity from
another endpoint's shape.

This JavaScript scan is intentionally a deterministic contract utility rather
than a parser. Computed expressions, dynamic property names, destructuring,
and data passed through arbitrary helper calls are outside its grammar. A new
payload-read style must extend the extractor and its regression fixtures before
use.
