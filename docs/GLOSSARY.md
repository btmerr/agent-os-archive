# Agent OS glossary

Every term the operator sessions use for Agent OS, in plain English.
Where a term is jargon, the phrase in brackets is what to say instead.
Kept in step with the code; if a definition and the code disagree, the code wins and this file needs a fix.

## Product words

These owner-facing terms are checked against the frozen vocabulary in
`agentos/product_copy.py`. Aliases name the same concept. Machine codes stay
unchanged across surfaces. The operator and diagnostic terms below remain
useful in their existing contexts.

- **Work**: An Idea record and its revision digest, before and through planning. Aliases: `idea`. Machine codes: `Idea`, `revision_digest`, `idea-`.
- **Build**: A Mission record carrying one approved unit of work. Operator, CLI and API references introduce it as Build (mission). Aliases: `mission`, `Build (mission)`. Machine codes: `Mission`, `mission_id`, `build_id`.
- **Plan (draft)**: The plan before approval, including the time the planner is writing it. Aliases: none. Machine codes: `DRAFT`, `PLANNING`, `building`.
- **Plan ready for approval**: A written plan with a live open approval Decision. Aliases: none. Machine codes: `SPEC_READY`, `needs_you`.
- **Approved**: Approval binds the exact Mission digest and base commit. Aliases: none. Machine codes: `APPROVED`.
- **Building**: A Build in progress, including verification, review and waiting. Aliases: none. Machine codes: `RUNNING`, `VERIFYING`, `REVIEWING`, `WAITING`, `building`.
- **Ready to review**: The draft pull request is open and has not merged. Aliases: none. Machine codes: `DRAFT_READY`, `ready_to_review`, `draft_ready`.
- **Finished**: The change merged, or the requested outcome was recorded as already satisfied without a new change. Aliases: none. Machine codes: `MERGED`, `ALREADY_SATISFIED`, `finished`, `merged`, `already_satisfied`.
- **Couldn’t finish**: A Build failed or requires recovery. The canonical label keeps its typographic apostrophe. Aliases: `Couldn't finish`. Machine codes: `FAILED`, `RECOVERY_REQUIRED`, `couldnt_finish`.
- **Stopped**: The Build was cancelled or superseded by a replacement. Aliases: none. Machine codes: `CANCELLED`, `stopped`, `superseded`.
- **Blocked (recomposition)**: A Program change could not be combined with the current base. Aliases: none. Machine codes: `RECOMPOSE_BLOCKED`, `blocked`.
- **Role**: A packaged instruction preset for execution or review. Aliases: none. Machine codes: `implementer`, `docs-upkeep`, `infosec`, `compliance`, `reviewer`.
- **Files it may change**: The approved Mission write scope, enforced during execution. Aliases: `writable paths`. Machine codes: `writable_paths`, `writable_paths.violation`, `scope_denied`.
- **Approval fingerprint**: The Mission and action digests that bind an approval to exact work and authority. Aliases: `digest`. Machine codes: `approval.digest_mismatch`, `approval.expired`, `approval.policy_moved`, `approval.authority_revoked`, `approval.governance_changed`, `approval.binding_missing`, `revision_digest`.
- **Decision**: A recorded question with an Answer and context, including its attention priority. Aliases: none. Machine codes: `Decision`, `Answer`, `decision.already_answered`, `P1`, `P2`, `P3`, `P4`.
- **Receipt**: A permanent record of the outcome and the completion claims it confirms. Delivery and owner acceptance are separate claims. Aliases: none. Machine codes: `Receipt`, `candidate`, `pull_request`, `merged`, `deployed`, `verified`, `independently_reviewed`, `owner_accepted`, `confirmed`, `failed`, `not_recorded`, `not_applicable`.
- **Review**: The binding independent review and the evidence state of each finding. Aliases: `independently-reviewed`. Machine codes: `Review`, `checked`, `uncertain`, `unchecked`.
- **Proof**: The evidence pack and the Evidence records it contains. Aliases: none. Machine codes: `Evidence`, `agentos-evidence-pack`, `pack_digest`.
- **Accept result**: Record the owner's acceptance of an exact result. Acceptance has no delivery effect. Aliases: none. Machine codes: `outcome.accepted`, `owner_accepted`.
- **Retry Build**: Run the approved plan again from the start when the server permits it. Aliases: none. Machine codes: `retry_run`.
- **Resume verification**: Repeat verification and review on the saved candidate, preserving the run. This qualifies the Work command's recovery meaning. Aliases: `agentos work recover`. Machine codes: `retry_pipeline`.
- **Retry delivery**: Repeat only delivery, preserving the run, verification and review. Aliases: none. Machine codes: `retry_delivery`.
- **Restore a checkpoint**: Restore saved state into a new local state root and activate it explicitly after checks. Aliases: `agentos recover restore`. Machine codes: `recover`, `restore`, `activate`.
- **Replace owner credentials**: Use offline owner recovery to replace credentials while workspace access remains fenced. Aliases: `agentos auth recover`. Machine codes: `auth`, `recover`.
- **Blocked reason**: The recorded category explaining why work stopped and what needs attention. An uncertain external effect must be checked before any repeat. Aliases: none. Machine codes: `external_effect_uncertain`, `approval_stale`, `scope_denied`, `authentication_expired`, `quota_exhausted`, `service_offline`, `verification_failed`, `unknown`.
- **Who pays**: The recorded payment route per phase, with separate Agent OS and infrastructure bases. Final billed-party wording remains an owner decision; this term sets no price or plan. Aliases: none. Machine codes: `provider_allowance`, `api_charges`, `unknown`, `agentos_charges`, `self_hosted`, `infrastructure`, `host_costs`, `payment-routes.v1`.
- **Request replay**: The idempotency reservation for an API write, distinguishing identical replay, a conflicting request and an interrupted write. Aliases: none. Machine codes: `Idempotency-Key`, `invalid_idempotency_key`, `idempotency_key_conflict`, `idempotency_incomplete`.
- **Page of results**: A cursor-bounded page of Work results. The current payload uses the presence of a next cursor rather than a separate has-more field. Aliases: none. Machine codes: `pagination`, `next_cursor`, `work.cursor_invalid`.

## How work moves

The path from a request to a merged pull request.

- **Agent OS**: The system that runs AI coding agents under rules: it plans, executes, verifies, reviews, and merges changes, and keeps a permanent record of everything it did.
- **idea**: A request written in plain text and put in a queue. It has not been turned into a plan yet.
- **backlog**: The queue of ideas nobody has planned yet.
- **Oracle**: The planner. It reads an idea and writes a precise spec. If the idea is too vague, it asks a question instead of guessing.
- **spec**: The exact plan for one mission: the goal, the files it may touch, the tests that must pass, and its limits. Once approved it cannot be changed, only replaced.
- **mission**: One unit of work from spec to merged code. Also called a Build on the phone and web app.
- **digest**: A fingerprint (a hash) of a spec or record. Approving a digest means approving exactly that text and nothing else.
- **engine**: The AI coding tool that does the work: codex, claude, grok, kimi, muse, opencode.
- **executor**: The engine that writes the code for a mission.
- **reviewer [binding review]**: A second engine that reads the finished change and can block it. "Binding" means its verdict is final, not advisory.
- **writable paths**: The only files and folders a mission is allowed to change.
- **verification commands**: The exact test commands that must pass before a change can be delivered.
- **delivery**: Opening the pull request on GitHub with the finished change.
- **merge grant**: Your standing permission for Agent OS to merge its own pull requests, listed per repository. No grant, no automatic merge.
- **automerge**: Merging the pull request without a human click, allowed only where a merge grant exists.
- **foreign repo**: Any repository that is not Agent OS itself, such as claude-recall.
- **managed clone [the registered copy]**: Agent OS's own copy of a repository under "Agent OS Repositories". Every mission works from that copy, not from whatever checkout you were in.
- **fast lane / guarded lane**: Two ways to run a mission. Fast skips verification and review for low-risk files. Guarded runs both for everything. A policy setting picks the lane; it is fixed at approval time.
- **guarded paths**: Files that always get the guarded lane no matter the setting: the enforcement code, the web routes, the agent instruction files.
- **enforcement core [the safety code]**: The handful of modules that decide what is allowed. Agents may never edit them on their own.

## The Brain

The part of Agent OS that acts like an operator instead of waiting for one.

- **Operator Brain**: An AI role that watches the mission board and proposes or takes the next action: plan an idea, approve a ready spec, retry a failure, report.
- **Assistant Brain**: The companion role that answers your questions in the chat. It can look but never act.
- **senses [read-only tools]**: Eight ways the Brain can look at reality before deciding: read a file, list a folder, search, read git history, read a mission, read a run's evidence. None of them change anything.
- **standing goal [the assignment]**: The durable Operator assignment you set with `/goal`, naming existing work by ID, or the repository assignment created by `/autopilot` for owner-queued Ideas. It can declare acceptance checks, a derived-Idea budget, and derivation paths, but the statement itself grants no execution authority and passing checks does not complete it.
- **verb / action**: One of the fourteen things the Brain can propose, such as plan_queued, approve, retry_pipeline, report_only.
- **ask-first**: The Brain proposes the action and waits for a human to press Authorize. The default for everything.
- **do-and-report**: The Brain takes the action first and tells you afterwards. Earned per repository and per kind of action.
- **trust ledger**: The score that decides ask-first versus do-and-report: three approved outcomes in a row for one kind of action in one repository, and that kind graduates.
- **ratification**: Your thumbs-up on one do-and-report outcome after the fact. Three in a row graduate an action; one thumbs-down resets the count.
- **graduate**: What an action kind does when it reaches three ratifications: it stops asking.
- **never-graduating**: Action kinds that always ask, by design: approving a spec, cancelling, merging, deploying.
- **delegation / exact-scope grant**: The scoped permission Brian requests with `/delegate-approvals` and authorizes in the cockpit, bound to the Goal digest, repository, epoch, and explicit action classes. Older version-2 grants keep their original classes; derived work requires a fresh grant containing `derived_idea` as well as eligible evidence, allowed Goal paths, and remaining budget.
- **acceptance check**: A JSON argv command declared under a Goal's `## Acceptance`, checked at a covered Mission's exact recorded merge SHA after canonical MERGED settlement. Passed, failed, unavailable, and absent (`not_recorded`) evidence describe the check, not Goal completion or live model success.
- **derived idea**: A proposed fix grounded in one eligible recorded evidence ID, with the file, regression test, and writable paths stated in its text. It retains graph provenance and requires the Goal's path and budget bounds plus explicit derived-work authority.
- **evidence node**: A graph record of an observation that can be cited and audited. For derived Ideas, eligible evidence is an Operator failed Goal acceptance Event or covered recovery-diagnosis Event recorded after owner authorization, not an arbitrary claim or a passed or unavailable check.
- **recovery diagnosis**: The Brain's written reason for why a mission failed and what one retry would fix. A retry without a diagnosis is not allowed.
- **retry budget**: How many automatic retries a diagnosis permits. Usually one.
- **touch [a human answer]**: Any answer a person gives during a run: an approval, a ratification, a rescue, a reply. "Zero touch" means the record shows none after you said go.
- **canary (Brain)**: A scored trial of five ideas used to decide whether the Brain has earned more autonomy.
- **rope report**: The weekly summary of what the Brain did on its own and how many times it needed you.

## Mission states

Where a mission is on its path. Written in capitals in the app.

- **SPEC_READY**: The plan is written and waiting for approval.
- **APPROVED / RUNNING**: Approved, then the engine is writing code.
- **VERIFYING / REVIEWING**: Tests are running in a sandbox, then the reviewer is reading the change.
- **DRAFT_READY**: The pull request is open. Automerge fires here if a merge grant covers the repo.
- **MERGED**: Done. The change is on main.
- **ALREADY_SATISFIED**: The engine found the work already done and said so with a sentinel line, so nothing was changed and the idea retires.
- **FAILED / RECOVERY_REQUIRED**: Something broke. Recovery required means the system thinks a retry could work.
- **RECOMPOSE_BLOCKED**: The change is fine but main moved underneath it and the two could not be combined automatically.
- **CANCELLED / SUPERSEDED**: Stopped on purpose. Superseded means a replacement mission took over the same goal.
- **respin / successor**: A replacement mission for the same goal after the first one failed or was cancelled.

## How changes are checked

The proofs a change must pass, and where they run.

- **preflight**: Checks run on a spec at approval time, before any code exists: are the test commands real, are the paths valid, is the base current.
- **contained verification [sandboxed tests]**: Running the mission's tests inside an operating-system sandbox (macOS Seatbelt) that blocks network and blocks writes outside a scratch folder.
- **hermetic [self-contained]**: A test that needs nothing from the outside: no network, no other process, no shared state. Only hermetic tests may run inside contained verification.
- **lane (tests)**: A named group of test modules that run together. The full list lives in tests/gate_manifest.json.
- **shard**: One slice of the full test suite run in parallel with the others. The deploy gate uses ten.
- **deploy gate**: The full test suite run against the exact commit on main before it is allowed to become the live service. Red gate, no deploy.
- **gate red / parked red**: The deploy gate failed on the current main, so main is stuck at the previous live commit until someone fixes it.
- **Fly gate offload**: Running most deploy-gate shards on rented Linux machines at Fly.io instead of your Mac. Any Fly failure falls back to running everything locally.
- **impacted-lane gate**: A smaller check run before pushing: only the test lanes touched by the change.
- **sealed proof [prove]**: Running a set of test modules in the sandbox and reporting the real exit code, so "tests passed" cannot be faked by a pipe or a summary.
- **adversarial review**: An independent agent told to break the change, not to praise it. Findings come back as blocking, should-fix, or note.
- **proof / receipt**: A permanent record that a check ran, bound to the exact commit it checked.
- **iOS proof**: Screenshots and test results from the iPhone simulator, bound to the source files they cover. A changed screen needs a fresh capture.

## Code-health rules

Mechanical limits that stop the codebase from getting worse.

> Ratchet is the word I use most. A ratchet turns one way: a measured number may go down but never up. Say the no-growth rule if it helps.

- **structure ratchet [the no-growth rule]**: A test that measures certain files (line count, complexity) and the whole repo (duplicated lines) and fails if any number is higher than the recorded value.
- **ceiling**: The recorded value a measure may not exceed.
- **baseline**: The file that stores the ceilings, tools/slopcheck_baselines.json.
- **toll [re-record]**: When code shrinks below its ceiling, the ceiling must be lowered to match in the same change. The landing tool writes that commit for you.
- **debt ledger**: A file of written owner decisions that allow one ceiling to rise once, with the reason.
- **hotspot**: A file pinned to the ratchet because it is large and busy, such as agentos/brain.py.
- **near-clone lines [duplicated code]**: Lines that appear in two or more places as the same six-line block. The count is ratcheted repo-wide.
- **census**: A count of a specific pattern in the code, ratcheted so it cannot rise. Example: direct reads of mission fields that should go through the typed contract.
- **slopcheck**: The tool that takes all these measurements.
- **seam [boundary]**: A clean line between two parts of the code where one could be swapped or moved without touching the other. Used when splitting a huge file.
- **move-only mission**: A mission allowed to relocate code but not to change it; the checker proves nothing new was written.
- **floor modules**: The list of enforcement-core files that no automatic process may ever edit.

## Running the machine

The processes and tools on your Mac.

- **serve**: The web server on port 4747: the app, the API, and the Brain all live in it.
- **worker**: The process that drives missions forward. Spawned by serve.
- **orphan worker**: A worker whose parent died. It keeps running on its own and the watchdog pages about it.
- **continuous deploy**: A macOS LaunchAgent that once a minute checks main, runs the deploy gate on any new commit, and restarts serve on the new code if the gate is green.
- **LaunchAgent**: macOS's way to run a program on a schedule for one user. Agent OS has four: deploy, watchdog, corpus refresh, factory report.
- **deploy checkout**: The machine-owned copy of the repo that serve actually runs from. Not your working checkout.
- **state root**: The folder holding everything the service remembers: the graph database, logs, tokens, worktrees. ~/.local/state/agent-os-v1.
- **watchdog**: A separate LaunchAgent that checks fourteen health conditions every two minutes and pages you when one fails.
- **worktree**: A second checkout of the same git repository in another folder, so work can happen in isolation. Missions and operator sessions each get one.
- **landing / landclean / operator rail**: Pushing finished commits to main through the tool that composes them in a clean clone, runs the impacted lanes, pays the toll, and pushes once.
- **fastlane**: The operator's command-line helper: ship a spec, watch a mission, wait for a deploy, land a branch.
- **classifier**: The safety filter in this Claude session that can refuse a command, for example killing a process or granting merge authority. It is not part of Agent OS.
- **attention issue [a page for you]**: A GitHub issue on btmerr/jamburgr labeled human-attention, created when work is blocked on something only you can decide.
- **posture**: The environment settings serve starts with: which engines are disabled, how many slots each has, the Fly gate app.

## The record

Agent OS never edits history. It appends.

- **graph**: The single database of everything that happened: a SQLite file of typed records and links between them.
- **node**: One record in the graph. Types include Idea, Mission, Run, Decision, Answer, Event, Receipt, Evidence, Memory.
- **edge**: A link between two nodes, such as "this Answer answers that Decision".
- **append-only**: Records are added, never changed or deleted. A correction is a new record that supersedes the old one.
- **supersedes / family**: The link from a newer revision to the one it replaces. All revisions of one idea form a family.
- **Decision / Answer**: A Decision is a question the system asks (approve this? authorize this?). An Answer is the response, recorded with who gave it.
- **Event**: A record that something happened, such as a state transition or a Brain action.
- **Receipt / Evidence**: Records that a check or effect completed, with what it saw.
- **actor / creator**: Who made a record: you (brian), the service (agentos), the Brain (operator-brain), or a policy rule (policy:...).
- **ULID**: The 26-character ID on every record. IDs sort in time order, so a bigger ID means later.
- **epoch**: A cut in the graph's history. Old records are archived under the previous epoch and the current one starts fresh but carries forward what still matters.
- **provenance**: The metadata on a record saying who created it and from what.
