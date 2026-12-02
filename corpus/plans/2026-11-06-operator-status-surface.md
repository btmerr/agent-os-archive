---
title: Progress, one operator place for projects, Builds, questions and live activity
source: repo
fetched: 2026-11-06
topics: operator, progress, projects, builds, decisions, activity, web, ios, design
kind: research
paths: agentos/web/, apps/ios/AgentOS/, agentos/server.py, agentos/project_plan.py, agentos/brain_product.py, agentos/brain_trust.py, tools/infra_watchdog.py
---

# Progress: one operator place for projects, Builds, questions and live activity

Status: proposed design, not queued. Owner request, Brian, 2026-11-06:

> the progress page you made for me is very nice. can you plan a project to
> add a substantially similar product surface to agent os? i want a place
> where an operator can see status of projects, builds, answer open
> questions, and see a live activity feed of whatever is going on.

Companion files:

- Project definition, ready for `POST /api/agent/v1/projects`:
  `corpus/plans/2026-11-06-operator-status-surface.project.json`.
- Clickable prototype with sample data, a private Artifact:
  https://claude.ai/artifact/9CiNZVe2tc43ayBwdGVMxy. It switches between web,
  phone browser, iPhone and iPad, every state, three viewers and four answer
  results. Every number and name in it is sample data.

The reference pages are two private Artifacts: the completion program
checklist (https://claude.ai/artifact/FZcHkw8xfp4Ga3hcEDHewc) and the release
decisions page (https://claude.ai/artifact/4VM4LK7uLmyimc4ZzSJyV2).

## The proposal in one paragraph

Add one operator page named **Progress** at `/progress` on the web, and one
**Progress** screen in the iPhone and iPad app. It shows the standing goal,
how much of every open project is delivered, the questions waiting for an
answer, what is moving right now, the health of the core, and a live log of
what happened, newest first. A person answers questions in place. The page
reads one bounded snapshot and one long-poll feed. Both come from new
server projections that stay cheap as history grows. Progress takes over the
health view of `/status`, and becomes the operator's first screen in place of
the cockpit's attention panels. It links to Build detail in Work, the Brain
thread, Pulse and Trust instead of copying them. The look stays the current
design system: indigo, sage, serif titles, light only.

## Who uses it and for what

| Person | Device | Job on this page |
| --- | --- | --- |
| Brian, the owner and operator | laptop browser | Check in a few times a day. See what is done, what is stuck and what needs him. Answer questions. Watch the drain during a work session. |
| Brian | iPhone | Answer a question from a push or a glance. Confirm that work is moving. |
| Brian | iPad | Read a project's full checklist and the feed side by side. |
| An operator agent (a Claude session watching the drain) | Agent API | Read the same snapshot and feed to spot stalls in minutes, without its own walk of the graph. |
| A future project member (multi-user is out of v1) | any | See only the projects they belong to. Answer only ordinary cards. |

The page is for watching and deciding. It is not where work is written
(Work), where a Build's proof is reviewed (Build detail), or where the Brain
is instructed (the Brain thread). It links to each of those.

## Words used on the page

Progress is operator tooling. The design system allows operator tooling to
name the Brain, because that is the name Brian uses. It still uses the
product words wherever they exist: **Builds** with their six states,
**Needs you**, **Work**. It never shows raw lifecycle labels such as
`RUNNING` or `SPEC_READY`, and never shows raw Event kinds.

"Project" on this page means a planning project: an Idea with status
`project` from `agentos/project_plan.py`. The governance code also uses
"project" for an access scope. The page never shows that second meaning.

Requirement status words. The server owns this mapping, the same way it owns
the six Build states. Clients never compute it.

| Status | API value | When | One line of detail |
| --- | --- | --- | --- |
| Done | `done` | The requirement is in the child Idea's `delivered_requirements`. | "Delivered by Build *title*, merged *date*." |
| Built, landing next | `landing_next` | Open, and the child's current Build that covers it is Ready to review. | "Draft PR #*n* is waiting to land." |
| In progress | `in_progress` | Open, and the child is planning, or its current Build is Building. | Stage and elapsed time, for example "Running checks, 12 min." |
| Needs you | `needs_you` | Open, and a question blocks the child: an open Decision on its Build, or a planning question waiting for a reply. | The question's title. |
| Waiting | `waiting` | Open, and the child waits for another group or Idea to land, or the Brain holds it. | "Waits for *group title*." |
| Blocked | `blocked` | Open, nothing is running, and no question can move it: the last Build could not finish, or planning failed. | The short failure reason. |
| Not started | `not_started` | Open, the child is queued, and nothing it waits for is pending. | "Queued." |
| Deferred | `deferred` | In `deferred_requirements`. | The recorded reason. |
| No delivery record | `no_record` | The child retired, and the requirement was neither delivered nor deferred (`unknown` in `progress()`). | "Closed without a delivery record." Counts as not done. |

## Information architecture

### First screen

One page, read top to bottom. On a desktop wider than 1100 px the activity
log moves into a right-hand column that stays in view while the main column
scrolls. Below that width, everything is one column, in this order:

1. **Title and goal.** "Progress" in the serif title face. Under it, the
   Brain's standing goal statement. With no active goal: "No standing goal.
   Set one in the Brain thread."
2. **Freshness line.** "Updated 14:32 UTC" (the snapshot's `observed_at`),
   a "Live" mark while the feed is connected, and "Last activity 3 min ago".
3. **Warnings, only when true.** Live updates stopped; offline; the quiet
   signal (see States). A warning is a full-width line in red or amber with
   words, never color alone.
4. **Tally.** One pill per requirement status with its count, across all open
   projects, then a thin stacked bar in the same order. Done is sage, Needs
   you is amber, Blocked is red, In progress is indigo. The bar is
   `aria-hidden`; the pills carry the numbers.
5. **Needs you.** Shown only when at least one real open question exists.
   Up to five question cards, oldest first within each tier, then "Show all
   *n* questions". Each card is answerable in place (see Answering).
6. **Right now.** The Brain's current headline and summary from
   `brain/status` `dashboard.now`, then its `dashboard.next` items as a short
   list. Below it, the Builds that are Building now: title, project, stage
   and elapsed time, with the historical median for that stage when the
   Build projection has one.
7. **Projects.** One row per open project: title, "12 of 20 delivered", a
   small stacked bar, and the count of questions and Blocked items. Sorted:
   projects with a question first, then Blocked, then active, then waiting.
   Closed projects sit behind "Closed projects (*n*)". A row opens the
   project.
8. **Builds.** Up to ten Builds that are not in a project, or that changed
   in the last day: title, Build state badge, updated time. "All Builds"
   opens the Builds list in Work.
9. **Health.** One line: "Core healthy. Deployed `3f807ced` 2 h ago.
   End-to-end check passed at 14:05 UTC." Or the first open watchdog
   finding in plain words. The line opens Health.
10. **Recent activity.** Thirty rows, newest first, each with a UTC time and
    one sentence. A day header separates days. "Open full activity" at the
    end.

### One tap deeper

| View | Web address | What it holds |
| --- | --- | --- |
| Project | `/progress#project-<id>` | The brief's first line, counts and bar, then each group as a checklist in dependency order. Each requirement shows its id, text, status pill and one line of detail, and links to its Build. Deferred reasons and "waits for" lines are shown, never hidden. The project's own activity is at the end. |
| Question | `/progress#question-<id>` | The card at full width, with the "Details" disclosure open: the risk packet from `GET /api/v1/decisions/{id}` for a Decision, or the full question text for a planning question. |
| Health | `/progress#health` | Every open watchdog finding, the deployed commit and its age, the failed release candidate if any, the worker heartbeat, and the last two end-to-end check results with reasons. This replaces `/status`. |
| Activity | `/progress#activity` | The whole feed with filters: All, Questions, Builds, Projects, System. "Show older" pages back by cursor. |
| Build | `/work#/builds/<id>` | Unchanged. Progress links to the existing Build detail and never copies it. |

Links out, in a quiet footer row: Brain thread (`/brain`), Pulse (`/pulse`),
Trust (`/trust`), Diagnostics (the cockpit, `/operator`).

## States

Every state has words. None is shown by color alone.

| State | When | What the page shows |
| --- | --- | --- |
| Loading | The first snapshot has not arrived. | Section headings in place, each with "Reading the latest status." No skeleton bars and no fake numbers. |
| Empty | No projects, no questions, no Builds, no activity. | Projects: "No projects yet. A project starts from a brief. Ask the Brain, or send it to `POST /api/agent/v1/projects`." Activity: "No activity recorded yet." The Needs you box is absent. |
| Partial | A list hit its bound (`bounds.truncated`). | "Showing 50 of 63 open questions." with a link to the full list. Counts are never presented as the lifetime total unless the server says so. |
| Stale section | One resource failed but has a last good value (`stale: true`). | A line under that section heading: "Shown as read at 14:02 UTC. The latest read failed." The rest of the page stays live. |
| Live updates stopped | The feed long-poll failed three times in a row, or no successful read for 2 minutes. | Amber banner: "Live updates stopped at 14:30 UTC. Retrying every 30 seconds." The "Live" mark goes away. |
| Quiet | The server's `quiet` flag: Builds are open or project work is open, no question explains the wait, and no activity row for 45 minutes. | Red line: "No activity for 52 minutes while 3 Builds are open." This mirrors the reference page's 45-minute red stamp. The server computes it; the client never infers it. |
| Offline | The browser or app reports no network. | Banner: "You are offline. This is what was read at 14:02 UTC. Answers are off until the connection returns." Answer buttons are disabled with that reason. Answers are never queued while offline: a card can expire or be answered elsewhere in the meantime. |
| Error | The snapshot request itself failed with no last good value. | "Progress can't be read right now (*code*). Retry." The Retry button re-reads the snapshot. |
| No access | `401` or `403`. | "This device can't read progress for this installation. Open it from the owner's browser, or ask the owner for access." No partial data. |
| Not answerable here | A question this viewer may not answer. | The card shows its options as text, no buttons, and the reason: see Authority. |
| Already answered | An answer arrives from elsewhere, or a send is refused with `decision.already_answered`. | The card shows "Answered by brian on iPhone at 14:05 UTC: Approve" and leaves the list on the next refresh. |
| Long content | Long titles, briefs or reasons. | Titles wrap to two lines and end with an ellipsis. The full text is one tap deeper. Nothing is clipped without a way to read it. |

## Answering questions

### What counts as an open question

Two kinds exist today. Progress shows both in one list.

1. **Decision cards** (`GET /api/v1/decisions`): Build approvals, recovery
   choices, review results, watchdog acknowledgements
   (`operator_attention`), queue tidy-up suggestions, and the Brain's own
   cards (authorization asks, trust and goal ratification, delegation and
   maintenance grants, the autopilot grant). The answer is one of the card's
   `options`.
2. **Planning questions.** A planning conversation in `PLANNING` with one to
   five numbered questions from the planner. The answer is free text, sent
   through `POST /api/v1/conversations/{id}/reply`, as Work does today.

Order: BLOCKED tier first, then NEEDS-YOU, then FYI, using the `tier` from
the notification contract (`agentos/attention.py`). Oldest first within a
tier, so nothing starves.

### The card

Like the reference decisions page, each card shows:

- the title, and what it is for: "Build: *title*" or "Project: *title*";
- why it is asking now (`why_now`);
- what it blocks, as links;
- what happens if nobody answers (`consequence_if_ignored`);
- one button per option, with its label (`option_labels`) and its effect in
  one line (`option_effects`). The card's `default` is marked "Suggested".
  The suggestion is not a choice made for the person;
- an optional note field (new, see Backend gaps);
- "Details", which loads the risk packet only when opened.

### The flow

1. The person taps an option. The button shows as selected. Nothing is sent
   yet.
2. A confirm row appears under the options. It names the effect and whether
   it can be undone, for example: "Approve starts this Build on
   btmerr/agent-os-v1. An answer can't be changed once sent." Buttons:
   **Send answer** and **Cancel**. The reference page saved at once; Agent OS
   answers close the card for good, so one confirm step is required.
3. Send posts `{choice, note}` to `POST /api/v1/decisions/{id}/answer` (web,
   CSRF protected) or `POST /api/agent/v1/decisions/{id}/answer` (app, with
   an `Idempotency-Key`). The button reads "Sending" and the card is locked.
4. On success the card shows "Answered: Approve" for two seconds and leaves.
   The feed shows the answer as a new row.
5. "Ask for changes" (`revise`) is never sent as a choice; the server refuses
   that with `decision.revision_context_required`. Progress opens a text box
   instead and sends the direction through the planning conversation, as
   Work's Build detail does.
6. A planning question shows a text box and **Send answer**. The draft is
   kept in local storage per question until it is sent, so a reload does not
   lose it.

### Refusals, in plain words

| Server code | What the card says |
| --- | --- |
| `decision.already_answered` | "Already answered by *who* at *time*: *choice*." |
| `decision.owner_channel_required` | "Only the owner can answer this. Open it in the owner's browser, or on a device the owner marked as their own." |
| `approval.expired` | "This approval expired at *time*. Agent OS will ask again if the work is still wanted." |
| `approval.digest_mismatch`, `approval.policy_moved`, `approval.authority_revoked`, `approval.governance_changed` | "The work changed after this was asked. A new question will replace it." |
| `decision.choice_invalid` | "That option is no longer offered. Refresh to see the current options." |
| network error or 5xx | "Your answer was not sent. It is still selected. Try again." The confirm row stays. |

### Authority: who may answer which card

The server already enforces these rules in `answer_decision`
(`agentos/service.py`), `OWNER_ONLY_DECISION_KINDS`
(`agentos/brain_trust.py`) and the owner device mark
(`agent-os principal owner <id>`). Progress shows the same rules before the
person taps, from a new `can_answer` field, so no button is a dead end.

| Card | Owner in the browser | Owner-marked iPhone or iPad | Other device token with project write access | The Brain |
| --- | --- | --- | --- | --- |
| Ordinary Build cards: approval, recovery, review, watchdog acknowledgement, queue tidy-up | Yes | Yes | Yes | Under its grant, in autonomous decision mode |
| Brain authorization asks, trust ratification, ratification grant, goal and maintenance delegation, autopilot grant | Yes | Yes | No | No |
| Goal ratification ("Review Operator Brain outcome") | Yes | No, web only | No | No |
| Planning questions | Yes | Yes | Yes | Through its corrective reply rules |

A finding from this design work: the Agent API answer route accepts a
goal-ratification answer from an owner-marked device and closes the card,
but the trust reader counts only browser answers (`agentos/brain_trust.py`,
the channel check in the goal judgment reader). That answer is recorded and
then ignored. Requirement R5 makes the route refuse it instead, so the card
stays open for the browser. This was read from the code on `origin/main`
(`d98dd3ee`), not reproduced on the live core.

## The live feed

### Source

A new activity projection. A tailer reads new graph rows in ULID order, in
bounded batches, and writes one plain-language row for each fact a person
cares about:

- a Build enters one of its six product states;
- a question opens, is answered (who, on which device, which choice, the
  note), or is withdrawn;
- a project is queued, a requirement is delivered or deferred, a project
  closes;
- the Brain plans, retries, corrects, lands or cancels work;
- a commit is deployed, or a release candidate fails;
- a watchdog finding trips or clears, or the end-to-end check passes or
  fails.

Facts with no rule are skipped, never shown raw. The tailer runs in the
worker, outside the serving process, as issue #1241 asks for heavy work.
Watchdog facts come from `status.json` changes, which the watchdog already
writes every two minutes.

Each row: `id` (the source fact's ULID, also the cursor), `at`, `kind`,
`tone` (neutral, good, attention, failure), `text` (at most 200
characters), `actor`, and `subject` references (Build, project, question,
commit).

### Ordering

By `id`. ULIDs sort by time, so rows appear in the order the facts happened.
The page shows newest first. The API returns pages newest first for
`before`, and oldest first for `since`, so a client appends without
re-sorting.

### Limits

- Page size 50 at most; the first screen shows 30.
- Long-poll waits at most 25 seconds, the same bound as
  `GET /api/agent/v1/events` and `GET /api/v1/cockpit/changes`.
- Long-polls share the existing server cap of 32 waiters. At the cap the
  server answers at once with an empty page and the same cursor.
- One long-poll per visible page or screen. Hidden pages and background apps
  stop waiting.
- The page keeps at most 200 rows in the document. Older rows drop off the
  end; "Show older" reads them back by cursor.
- A screen reader hears only new questions, not every feed row.

### Live transport and reconnect

No SSE exists in the serving process today. Two long-poll transports do:
the Agent API events wait and the cockpit change wait. The iPhone app
already long-polls events. Progress uses the same pattern, so the feed
long-poll is the single live transport for web and app:

1. Read the snapshot. It carries the newest activity cursor.
2. Wait on `GET /api/v1/progress/activity?since=<cursor>` (app: the Agent API
   twin).
3. New rows go to the top of the log without moving the reader's scroll
   position or focus. Any new row also schedules one snapshot refresh,
   coalesced to at most one every 2 seconds.
4. A safety refresh of the snapshot runs every 90 seconds, as the cockpit
   does.
5. On failure, retry after 1, 2, 4, 8, 16 and then every 30 seconds. After
   three failures show "Live updates stopped".
6. On reconnect, wait from the last cursor. If more than one page of rows
   was missed (`has_more`), read the snapshot again and show "Some earlier
   updates are only in the full activity view."
7. When the page becomes visible again, read at once instead of waiting for
   the next tick.

## Web, iPhone and iPad parity

The server owns every meaning: requirement status, Build state, question
tier, who may answer, the quiet flag, the health verdict and the feed text.
Each client renders it. The `ui-surface-parity` skill applies.

| | Desktop web | Compact web (phone browser) | iPhone app | iPad app |
| --- | --- | --- | --- | --- |
| Entry | `/progress`; links from Settings, the cockpit header, Pulse | same | Operator sheet, first row "Progress" | same, or the sidebar of the Operator sheet |
| Layout | Main column plus a sticky activity column above 1100 px | One column; activity at the end | Native `List` with sections and a large title | Split view: sidebar (Overview, Projects, Questions, Activity, Health) and a detail column; the activity log shows in an inspector column in landscape |
| Answer | Inline card, confirm row | Same, full-width buttons | Inline card; confirm in a native confirmation dialog | Same as iPhone |
| Live | Feed long-poll while visible | Same | Feed long-poll while the screen is visible | Same |
| Targets | 40 px | 40 px | 44 pt | 44 pt, plus pointer and keyboard |
| Titles | Instrument Serif | Instrument Serif | New York | New York |
| Push | None new | None new | Existing pushes. A Decision with no Build opens in Progress. | Same |

Progress adds no new push and changes no push payload. Pushes stay limited
to Needs you, Ready to review and configured failures, and still deep-link to
`agentos://decision/<id>`. What changes is where the app opens a card that
has no Build (most Brain cards, watchdog acknowledgements). Today the app
looks for the card's Build and, finding none, opens the card alone in a
sheet over the Builds tab (`routeDecisionArrival` in `ConsumerViews.swift`).
It will open the card in Progress instead. On the web every question has its
own address, `/progress#question-<id>`.

The iPhone and iPad apps use the existing transitional token layer until
the native Work, Canvas and Builds migration reaches them, as the design
system allows. Meanings and copy must match the web exactly; visual detail
may differ during that migration.

Light only. The design system supports only light today and the app's
transitional layer is dark by default; the release decision D4 records dark
mode for later. Progress follows whatever D4 decides, through tokens.

## Performance limits

Issue #1241 sets the rule: every read the page makes is bounded, and none
walks history in a request.

| Read | Bound | Budget on the core, warm |
| --- | --- | --- |
| `GET /api/v1/progress` snapshot | 10 questions (with total), 25 projects, 20 active and 10 recent Builds, 30 activity rows, health from files; encoded size at most 96 KiB | p95 300 ms |
| `GET /api/v1/projects` list | 50 per page, cursor | p95 200 ms |
| `GET /api/v1/projects/{id}` detail | 40 children and 40 requirements, the project plan's own limits; the latest 3 Builds per child | p95 500 ms |
| `GET /api/v1/questions` | 50, cursor | p95 200 ms |
| `GET /api/v1/progress/activity` | 50 per page; wait at most 25 s | p95 150 ms when rows exist |

How they stay bounded:

- Project summaries (counts per status, question count, active Build count,
  last change) are kept in a projection table. They are updated when a child
  Idea, its requirement ledger or one of its Builds changes. A request reads
  rows, not children. A backfill fills the table in bounded batches outside
  the serving process.
- The feed is an indexed range read on `id`.
- The snapshot follows the cockpit snapshot contract: each resource has
  `value`, `observed_at`, `available`, `stale`, `error` and `bounds`, keeps
  its last good value on failure, and fails alone.
- Pulse reports, the scoreboard and doctor stay out of the snapshot. They
  remain on their own pages.
- The proof runs on a disposable dataset at today's history size and at ten
  times that size. Query counts and rows read per request must not change
  between the two. Latency is recorded at both sizes.

## What it replaces, absorbs and links to

| Existing screen | Decision | Why |
| --- | --- | --- |
| `/status` | **Absorbed.** Its content becomes Progress's Health line and Health view. `/status` redirects to `/progress#health` once that view ships. `GET /api/v1/infra-status` stays. | Health is part of "what is going on". One place is the request. |
| `/operator` cockpit | **Replaced as the first screen, kept for diagnosis.** Progress takes over its Needs you, In flight and Activity panels. The cockpit keeps the Brain conversation, backlog editing, history search, the graph view, the scoreboard and mission internals. Its header gains a Progress link. | The cockpit is a diagnosis tool in the retired cockpit style. Rebuilding all of it is the major redesign Brian deferred. |
| `/brain` | **Linked.** The "Right now" section reads the Brain's dashboard; "Open the Brain thread" links to it. | Instructing the Brain is a conversation, not a status. |
| Work, Builds list and Build detail | **Linked.** Each Build row opens Build detail. The global navigation stays Work, Builds, Library. | The design system fixes the consumer navigation. Build detail already owns proof, chronology and recovery. |
| `/pulse` | **Linked.** | A 36-hour factory report, not live status. |
| `/trust` | **Linked.** | Deployment evidence, not live status. |
| iPhone Operator sheet | **Progress becomes its first row.** "Operations" stays below it until Progress answers every card kind the app answers, then a later change removes it. | One place on the phone too, without breaking the app's current paths. |
| The two private reference Artifacts | **Superseded for live status** once Progress is live on the core. | They are hand-updated by Claude. Progress reads live state. |

## Backend gaps

Each gap names the requirement that closes it.

1. **No project list.** Only `POST /projects` and `GET /projects/{id}`
   exist, Agent API only. Add a bounded, paged list from a summary
   projection, with browser twins. (R1, R3)
2. **Requirement status is too coarse.** `progress()` reports delivered,
   open, deferred and unknown, with no link to the Build doing the work. Add
   the server-owned status, the detail line, the Build reference and
   "waits for". (R2)
3. **Questions live in two places.** Decisions and planning questions are
   separate reads. Merge them into one bounded, ordered list. (R4)
4. **Clients learn who may answer only by being refused**, and one refusal
   is missing: a device answer to goal ratification is recorded and then
   ignored. Add `can_answer` per viewer and refuse what cannot count. (R5)
5. **Answers carry no note.** The reference page has one. Add an optional
   note to the answer routes and record it on the Answer. (R6)
6. **No plain-language feed.** `GET /api/v1/activity` returns raw graph
   appends; the events API covers only Mission-linked Events in raw form.
   Add the activity projection and its paged, long-poll read. (R7, R8)
7. **No single bounded snapshot for this page.** The cockpit snapshot is
   browser-only and shaped for the cockpit. Add a Progress snapshot with
   Agent API twins for the app. (R9)
8. **Stalls are not visible as a fact.** Add the server-computed quiet flag.
   (R10)
9. **Health is a separate page with no API twin for the app.** Add the
   health summary to the snapshot. (R11)
10. **No proof that these reads stay bounded.** Add the 1x and 10x dataset
    proof. (R12)
11. **Questions with no Build have no home in the app.** The app opens
    them alone in a sheet over Builds. Open them in Progress. This is app
    routing only; no push payload changes. (R25)

## Success criteria

1. On the deployed core, `/progress` shows every open project with counts
   that match `GET /api/agent/v1/projects/{id}` for each of them.
2. Every open question in `GET /api/v1/decisions` and every planning
   question waiting for the owner appears in Needs you, and nothing else
   does.
3. Brian answers a Build approval from Progress on the web and from the
   iPhone. Each answer reaches the same server route Work uses, and the feed
   shows it within 5 seconds.
4. A card the viewer may not answer shows no buttons and says why. No
   answer the server would ignore can be sent.
5. A new Build state change appears in the open page's feed within 5
   seconds, without a reload.
6. Stopping the serving process for a minute shows "Live updates stopped";
   restarting it recovers without duplicated or missing rows.
7. With ten times today's history, the snapshot, project, question and feed
   reads issue the same number of queries and read the same number of rows
   as at today's size.
8. `/status` redirects to the Health view, and the watchdog's front-door
   check covers the `/progress` page and its assets.
9. Web and app show the same status words, counts and question text for the
   same snapshot.
10. Owner touches for this project: approval of the project, plus answers to
    the open questions below. Nothing else.

## Decisions (Brian, 2026-11-06: "all yes")

1. **Where Progress lives.** Add `/progress` now and keep `/operator` as the
   cockpit. Whether `/operator` later opens Progress waits with the deferred
   release decisions.
2. **Owner questions live in Progress.** Questions like the 24 release
   decisions are raised inside Agent OS as Decision cards, so they appear in
   Needs you instead of on a separate page (R26).
3. **The quiet signal is page-only.** 45 minutes, shown on the page, with no
   push. The watchdog already pages real stalls.
4. **Local time.** Every time on Progress shows in the viewer's local time
   zone, on web, iPhone and iPad (R27). This replaces the earlier proposal of
   UTC everywhere.

## How it gets built

The project file lists 25 requirements in 7 groups. Backend groups come
first; the screens depend on them:

0. Project list and requirement status (R1 to R3).
1. One list of open questions (R4 to R6).
2. Plain-language activity feed (R7, R8).
3. Progress snapshot, quiet signal, health and the read budget (R9 to R12).
4. The web Progress page (R13 to R16).
5. Web project, health and activity views, and entry points (R17 to R20).
6. iPhone and iPad Progress (R21 to R25).

Each group is sized for about three Builds of at most 6 files and 1,200
changed lines each. Groups 0, 1 and 2 can run side by side.
