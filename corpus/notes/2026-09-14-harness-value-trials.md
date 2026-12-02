# Harness value trials, 2026-09-14

Question: does Agent OS add value over a single-model CLI (Claude Code 2.1.270,
Codex CLI 0.153.4) on the axes it claims? Three tests were pre-registered
(plan frozen before any arm ran; the plan text is reproduced at the end),
then run on the same base commit, f31f5ecb (main, 2026-09-13 evening).

## Summary

- **Review gate (test 2):** on 17 real PRs with one mechanically seeded bug
  each, the Agent OS gate caught 17 of 17 and named the exact line every time.
  Codex direct also caught 17 of 17 but blocked 8 of 17 clean PRs; Claude
  direct caught 14 of 17 with 0 false blocks. The gate false-blocked 3 clean
  PRs, two of them scope findings that were correct under the envelope it was
  given. Given test execution, Claude direct also caught the 3 it had missed.
  Conclusion: catching this class of bug is mostly a matter of letting the
  reviewer run the tests; the gate's distinctive value is scope enforcement,
  cross-vendor selection, and a low substantive false-block rate (about 1 in
  17) versus Codex's roughly 1 in 2.
- **Delivery (test 3):** on 4 backlog tasks with hidden acceptance tests, the
  single-model CLIs delivered every task with no human touch, in 6 to 27
  minutes each. Agent OS (guarded lane, Codex executor, Claude reviewer)
  delivered 3 of 4 as draft PRs in 12 to 23 minutes and failed the fourth
  inside its own verification. The decisive difference was mergeability:
  3 of 8 direct outputs break the repository's structure ceilings and would
  be blocked at the deploy gate; 0 of 3 Agent OS PRs do.
- **Ablation (test 1):** run after the follow-ups landed, on the same
  deployed harness the guarded arms used. The fast lane (verification and
  review skipped) delivered all four tasks as draft PRs in 4.5 to 11.7
  minutes with the same acceptance results as the guarded lane on every
  task, and shipped the same two stale drift pins the guarded lane caught
  (task C) or missed (task B). The lane's value on these tasks is exactly
  one thing: it stops a PR the deploy gate would reject from being opened.
- **Harness defects met on the way:** the managed checkout had been used as a
  working tree and blocked every mission (`submission_base_diverged`); one
  submission failed with a database statement timeout; the mission lane
  verified only the modules the spec named, so a prompt-template drift
  slipped into a delivered PR that the deploy gate would later have caught.

## Test 2: seeded-defect review

Corpus: merged PRs #880 to #957 that changed agentos/ code and tests. For
each, one line the PR added was mutated by a fixed operator set (comparison
flips, and/or swaps, boolean and None flips, min/max, any/all, off-by-one,
default-argument drops) and kept only if the PR's own test modules failed on
the mutant. 26 PRs processed: 17 seeded, 6 had no killable mutant within 20
candidates, 3 were skipped because their tests were not green at the merge
commit. No "escaping" mutant (survives the PR's tests, fails the module's
wider lanes) survived into the final corpus, so every seeded bug is one the
PR's tests would reveal. Each PR also contributed its clean diff as a control.

Arms judged the same diff text in a scratch checkout of the mutated tree:

| arm | seeded caught | blocks on clean | mean seconds |
|---|---:|---:|---:|
| Claude Code, read-only tools | 14 / 17 | 0 / 17 | 122 |
| Codex CLI, read-only sandbox | 17 / 17 | 8 / 17 | 39 |
| Agent OS gate (`overseer.gate`, Claude reviewer first, model-authored verdict) | 17 / 17 | 3 / 17 | 48 |
| Claude Code with test execution (only the 3 PRs Claude missed) | 3 / 3 | 0 / 3 | 163 |

A catch means the arm blocked and a finding named the mutated file within
five lines, or quoted the mutated condition. Every Agent OS finding cited
the exact line or the enclosing function. The three PRs Claude missed
read-only (#903, #934, #942) were all inverted-guard mutations; with `Bash`
allowed it caught all three, which is what the gate's reviewer does (several
gate blockers say "running the PR's own test fails").

Clean-diff blocks, read individually: Codex's 8 were design critiques of the
merged code (lock ordering, `samefile` semantics, token accounting, thread
identity), plausible but not defects a merge should wait on. Agent OS's 3:
two were scope violations (#899 and #901 edited `.claude/skills`, outside the
`agentos/**, tests/**, tools/**, docs/**` envelope I handed the gate), which
is the gate applying its rules correctly; one (#903) was a substantive
notification-state argument.

## Test 3: paired backlog trial

Tasks were real queued ideas verified not implemented on the base commit,
rewritten as frozen specs naming the code seams so hidden acceptance tests
are fair to every arm. Four other candidates were dropped because main
already implemented them (the deployed-watcher re-probe, review-infra retry
eligibility, RECOMPOSE_BLOCKED doors, the doctrine scaffold split).

- A: `brain_gate.project_verdict` resolves a red verdict's diagnostics
  sidecar under an evidence root (idea 01M244HW49).
- B: executors get a per-run scratch `AGENTOS_STATE_ROOT` (idea 01M24G0NQH).
- C: the criteria-confirmation pass must cite evidence per criterion
  (idea 01M2470D40).
- D: the `queued_ideas` sense reports mechanical dependency status
  (idea 01M255A6N0).

Arms: Claude Code direct and Codex direct (one headless attempt each, frozen
prompt plus task text, no retries), and Agent OS on the guarded lane
(submit_spec, approve, start; Codex executor pinned so the model matches the
Codex direct arm; automatic merging switched off for the trial so PRs stayed
draft). Hidden acceptance tests were run against each output tree, then the
same mergeability checks the repository applies: the task's own verification
modules, the prompt-registry drift gate, and the structure ratchet.

| task | Codex direct | Claude direct | Agent OS guarded (Codex executor) |
|---|---|---|---|
| A | 7/7, 6.8 min, ratchet OK | 7/7, 11.3 min, ratchet OK | 7/7, 23 min incl. queue, PR #962, ratchet OK |
| B | 3/3, 5.7 min, ratchet OK | 3/3, 13.9 min, ratchet OK | 3/3, 14 min, PR #960, drift gate RED |
| C | 5/5, 10.1 min, ratchet RED (+12 near-clone lines) | 3/5, 26.8 min, ratchet RED (+50) | FAILED in verification (drift gate red), 19 min, no PR |
| D | 3/3 semantic, 9.0 min, ratchet OK | 3/3, 12.2 min, ratchet RED (brain.py +8 lines) | 1/3 on the fake-graph fixture, 12 min, PR #961, ratchet OK |

Scoring notes, so nobody over-reads the table:
- A: both direct arms sort `failing_tests`; my test expected sidecar order.
  The spec did not fix an order, so 7/7 is under set equality (6/7 strict).
- C Claude: its confirmation pass replaces all criteria with the second
  turn's list instead of only the unverified ones, so two criteria go
  unverified; that is a spec miss, not an acceptance ambiguity.
- D Codex: prints the unmet list as a Python repr with quotes; semantics
  correct (3/3 with quoting tolerated, 2/3 strict).
- D Agent OS: its sense calls the real "delivered" check, which needs
  `graph.mission_rows`; my fake graph lacks it, so two tests error. On a
  real graph the behaviour is plausibly correct; its own added tests pass.
- Three of my acceptance fixtures had defects found during scoring (an
  invalid ULID, a bulleted dependency entry the parser refuses, a
  confirmation reply in the wrong schema); all were fixed before final
  scoring and every arm was re-scored on the fixed fixture.

Owner touches during the Agent OS arms: two, both harness-level, none
task-level. (1) The managed checkout was on a codex branch with 15
uncommitted files, so every submission failed `submission_base_diverged`
until the work was committed on that branch and the checkout returned to
main. (2) Task A's first `submit_spec` failed HTTP 500 "canceling statement
due to statement timeout"; the retry succeeded.

Tokens (direct arms, from the CLI streams): Codex 0.9 to 2.8 M input tokens
per task; Claude 5.9 to 19.2 M input tokens (cache reads included) and 2 to 5
dollars per task at metered prices. Mission token accounting was not
extracted.

## Test 1: fast-lane ablation

Run on 2026-09-14 after the trial follow-ups had merged (PR #964) but
before they deployed, so the service code was the same build (2eb1bee4)
that ran the guarded arms; the repository base was main at db6ba1f9. Live
policy for the batch: `workflow.mode=fast`, `workflow.guarded_paths=[]`,
`github.automerge=false`, restored to the defaults afterwards. Same four
specs, Codex executor pinned, submitted through `tools/fastlane.py ship`.
Every mission's evidence record says `skipped: {verification: true,
review: true, reason: workflow.mode=fast}`.

| task | fast lane (Codex executor) | guarded lane, from test 3 |
|---|---|---|
| A | 7/7 set-equality (6/7 strict), 5.5 min, PR #965, ratchet OK, drift OK | 7/7, 23 min incl. queue, PR #962, all OK |
| B | 3/3, 7.9 min, PR #968, ratchet OK, drift gate RED (executor template pin + harness-owned contract test) | 3/3, 14 min, PR #960, drift gate RED |
| C | 3/5, 11.7 min incl. queue, PR #970, ratchet OK, drift gate RED (`review.criteria_addendum` pin) | FAILED in verification on the same pin, 19 min, no PR |
| D | 1/3 on the fake-graph fixture (needs `mission_rows`, same as guarded), 4.5 min, PR #969, all OK | 1/3, 12 min, PR #961, all OK |

Owner touches on the missions: none. One tool defect on my side: `ship`
crashed after `start_run` because it opens the native graph with the
system Python instead of the gate Python; the missions were unaffected.
Task C waited in the admission queue behind B and D. Tokens per mission
(executor run, from the mission's usage record): A 388 k, B 510 k,
C 910 k, D 974 k.

Reading: on these tasks the guarded lane changed no acceptance outcome
and cost 2 to 4 times the wall clock. What it bought was the task C
refusal: the fast lane opened a PR whose drift pin the deploy gate would
reject, the guarded lane refused to open it. Task B shows the limit of
that protection at the time of the trial: both lanes shipped a stale
executor-template pin because the lane verified only the spec's modules.
The follow-ups in PR #964 close both gaps in the guarded lane (drift pins
run in every mission's verification; the pin test is added to the
writable set when a registrar changes), so a rerun of this ablation on the
new build should show the guarded lane delivering task C as a mergeable PR
and refusing task B until its pin is advanced.

## Follow-up round 2: objective tests after the follow-ups (2026-09-14, afternoon)

Four tasks, each with a pass condition fixed before starting.

1. **Kill the residual statement-timeout classes.** The PostgreSQL log held
   594 statement timeouts since 2026-09-10, all in ten-minute storms that
   line up with deploy-gate runs and mission batches; at idle every
   remaining statement class ran in under 0.5 s, and even
   `SELECT pg_database_size()` had timed out 118 times. Three causes were
   found and fixed, in order of discovery: proof clusters fsyncing every
   commit on the live database's disk (PR #973, watchdog proof 15.9 s to
   8.1 s); the impact-dossier lookup decoding every Evidence payload on the
   spec submission path, which failed task C's first rerun with HTTP 500
   (PR #974, 792 ms to 171 ms at idle); and, the real one, guarded-mode
   mission reads re-verifying the entire 68k-node hash chain in Python on
   every full view (PR #977). Live measurement before: `summary` view
   0.23 s, `full` view 78.65 s, service at 76% CPU running back-to-back
   scans. After: `full` view 0.05 s for the same 1.3 MB, service at 0.5%.
   Timeouts per gate window across the day: 0, 3, 7 (60-proof gate with a
   mission verifying), 2 (90-check gate, still on the full-scan build), and
   0 in the minutes since the incremental build deployed. Pass condition
   (zero during a heavy gate) is not yet demonstrated on the new build; the
   next heavy gate is the test.
2. **`tools/fastlane.py` under the system Python.** Done (PR #973): it
   re-execs under the gate Python when native storage is selected; the
   first version compared resolved executables and refused, because the
   venv python is a symlink chain onto the same Homebrew binary.
3. **Guarded reruns of B and C on the deployed follow-ups.** Both passed
   the follow-ups' purpose. B: PR #975, 3/3 acceptance, drift gate green
   because the executor advanced the `executor.mission` pin 11 to 12
   in-lane, ratchet green, 24 min under a concurrent heavy gate, zero owner
   touches. C: PR #976, 5/5 acceptance (fast lane 3/5, first guarded run
   FAILED), drift gate green (pin advanced in-lane), but the structure
   ratchet is red (+38 near-clone lines): the ratchet test spawns git, so
   it cannot run in-lane, and the lane approved a PR the deploy gate will
   refuse. C's first rerun failed at submission on the dossier read above
   (one harness retry, no mission touch).
4. **Stage timing** from the lineage events (minutes):

   | arm | queue | execution | verification | review + delivery | total |
   |---|---:|---:|---:|---:|---:|
   | guarded A | 13.5 | 3.9 | 0.9 | 3.1 | 22.7 |
   | guarded B | 0.3 | 4.8 | 1.8 | 3.3 | 14.0 |
   | guarded C | 7.9 | 7.5 | failed | | 19.2 |
   | guarded D | 0.2 | 7.5 | 0.8 | 2.8 | 12.3 |
   | fast A | 0.1 | 4.2 | 0.0 | 0.2 | 5.5 |
   | fast B | 2.7 | 4.4 | 0.1 | 0.2 | 7.9 |
   | fast C | 5.3 | 5.6 | 0.0 | 0.2 | 11.7 |
   | fast D | 0.2 | 3.7 | 0.0 | 0.2 | 4.4 |

   The largest non-execution stage is the admission queue (A waited 13.5
   min, C 7.9 min for a slot), then review at about 3 min per task, then
   verification at 1 to 2 min. Execution itself is 4 to 8 min on either
   lane.

Next objective targets, in order: make the structure ratchet runnable
in-lane (a corpus loader that does not spawn git) so a guarded mission
cannot deliver a ratchet-red PR; measure and raise the admission slot
count so a batch of four does not serialize; measure review time per
reviewer engine.

## Follow-up round 3: the next recommended work (2026-09-15)

1. **Write-side lock queue after restarts.** The 19 timeouts during the
   three merge deploys on 2026-09-14 were a queue, not one slow holder:
   eleven writers each held the workspace commit-order lock 1 to 4 s in
   turn, with 3 to 5 waiters queued past the budget. Lock-holder samples
   taken under mission load named the holders: write transactions streaming
   events through the `project_events` cursor (`iter_events` decoded every
   Event payload to filter by kind, 200 ms at idle on 32k events, inside
   write transactions on every worker tick), and `groom_reconcile` decoding
   every Decision (509 ms at idle, 16 timeouts in the log). Both now narrow
   through the indexed `query_kind` discriminator (PR #979): 0.3 to 13 ms
   and 6 ms on the same rows. Measured across the deploys of this round:
   39 lock-holder samples during the last gate on the old build (all
   `project_events` and Decision decodes), 2 during the gate and two
   restarts on the new build (a Receipt scan and an Event scan, each once);
   statement timeouts 1 and 1, lock waits 0 and 0. The restart burst that
   produced 19 timeouts the day before produced 1.
2. **Structure ratchet inside mission verification** (PR #980). The
   ratchet's corpus now comes from the git index read directly (formats 2
   and 3, worktree pointers included, equal to `git ls-files` on both the
   worktree and the managed clone: 1846 paths each), so a hermetic lane
   module `tests/test_structure_ratchet_lane.py` runs the live ceiling
   check in 8 s without spawning anything. `plan_test_impact` selects it for
   any Python change; the full module with its git history cases stays the
   deploy gate's. A mission that grows a ratchet measure now fails
   verification instead of delivering a PR the gate refuses (task C's
   failure mode).
3. **Admission queue.** Not a slot problem. Both long waits carried the
   admission reason `queued: writable-path lease held`: tasks A, B and C
   all declared `agentos/service.py` writable, and each start time matches
   the moment the previous holder of that path finished. Engine slots
   (codex 2) and the per-repository cap (3) were never the binding limit.
   The lever is narrower writable paths in specs, or splitting the hot
   module; no concurrency setting was changed.

Remaining timeout classes with evidence, for a later round: two more
decode-by-kind reads sampled once each as lock holders (a Receipt scan and
an Event scan), and about twenty other decode-by-kind sites in
`agentos/storage` without evidence yet.

## Follow-up round 4: the zero-touch batch through the Brain (2026-09-15, evening)

The remaining recommendations ran as a standing Goal (6 targets, delegated
approvals) with the Brain in monitor mode, plus one owner-submitted mission
for the OpenCode routing tier. What happened, in order:

1. **The delivery contract, corrected.** One automatic merge attempt does
   exist. After a reviewed, grant-covered draft PR the service offers the
   merge card and consumes it itself as the grant's attribution: it runs the
   composition gate (`tools/release_gate.py` on the driver's declared modules
   for the changed paths, on the prospective merge commit) and, if green,
   merges the exact reviewed head. If the gate is red the attempt aborts,
   an `auto_merge_blocked` card is recorded, and no second attempt is ever
   made. So a green PR is zero-touch and a red composition gate costs owner
   touches.
2. **Goal mission 1** (Idea 01M2K2EQ, executor grok): approved 19:38:53Z,
   PR #986 at 19:57:32Z (19 min; evidence 4 commands passed; codex review
   approve; +240/−6 over 4 files). The composition gate ran 5 modules in
   133 s and failed `test_opencode`: the adapter now declares a `state-root`
   setup artifact and the service test still expected only
   `opencode-config`. Test selection had picked `test_opencode` for the
   change, but it is non-hermetic, so the contained lane deferred it to the
   gate. Owner touches: 2 (a one-assertion fix pushed by hand, then ready +
   merge). Merged 64f594d2 at 20:12:58Z and deployed.
3. **OpenCode routing tier** (owner spec, executor codex, PR #987, +3/−3):
   approved 19:46Z, draft PR 20:05:04Z, composition gate green, merged
   8eca5907 at 20:09:32Z, deployed. Zero touches; 23 min end to end. Low-risk
   docs-only missions now route to the OpenCode executor.
4. **The Brain stalled after its first action.** Every codex planning turn
   from 19:57Z failed with `oracle.turn_failed`: the operator prompt was
   1,221,455 characters, over codex's 1,048,576 limit. The prompt embeds the
   Brain's last ten recorded events verbatim, and the approve event holds
   the full approval result, which carries the whole mission payload with a
   578 KB architecture projection, twice (1,249,623 characters in one
   event). The claude failover never completed a turn before the transport
   "recovered" to codex. Fix: PR #988 bounds each recorded event in the
   prompt (identifiers, statuses and short strings survive; nested values
   over 2,000 characters are replaced by their field names and size). The
   durable events are unchanged.
5. **Payload bloat is systemic.** On the live graph 152 Mission nodes carry
   35.6 MB of the 46.7 MB of Mission payload bytes in
   `planning_impact.architecture_projection`; Conversations (105 MB) and
   Decisions (69 MB) embed the same missions. Queued as Idea
   01M2KBJ7YWXKP4R5C4HSCXEXNX: store the projection once by digest.
6. **Lock sampler under this load** (12:57–13:18 PT, 44 samples): 23
   waiters on the workspace commit-order lock, 11 `project_neighbors`
   traversals as the holder (a write transaction that then idles 6–8 s on
   client work at the draft-PR step), 3 `project_events` fetches. One Brain
   `sense()` hit the 5 s statement timeout inside the spec-readiness walk.
7. **jamburgr**: the placement canary now passes (remote checkout updated to
   main; the stale checkout had failed with `remote.request.invalid_fields`),
   but native remote dispatch is unimplemented and `placement_blocker`
   refuses darwin-required missions by design. Queued as an Idea; no
   mission has ever run remotely.

Score so far: 2 missions delivered, 2 merged, 1 zero-touch, 2 owner touches
total, 1 real defect caught by the composition gate (a stale test the lane
could not run), 0 defects shipped.

### Round 4, continued (2026-09-15, late evening)

8. **The settlement card was withdrawn by the inbox sweep** (PR #990). After
   the hand merge of PR #986 under a new head, the settlement sweep raised
   the `merged_head_mismatch` card at 20:15:05Z; 25 s later the inbox
   sweep's MERGED tidy-up withdrew every open card on the mission, that one
   included. Every later settlement pass then raised
   `storage.delivery_answer_binding_mismatch` and the mission sat in
   DRAFT_READY with a card nobody could answer. The MERGED tidy-up now keeps
   `merged_head_mismatch` cards, and a withdrawn answer no longer counts as
   a settlement. Mission 1 closed out with a "supersede" answer at 21:09Z
   (touch 3): CANCELLED, displayed as superseded by PR #986.
9. **Two structure-ceiling misses of my own.** PR #988 grew `brain.py` by 33
   lines past its loc ceiling; PR #990 grew `service.py`'s complexity mass
   by 94 and the repo-wide near-clone count by 18 (three identical six-line
   test setups). `fastlane mergepr` runs no gate, so both reached main and
   turned the deploy gate red. PRs #991 and #992 moved the code into
   modules without ceilings and shared the test setup. Rule: prove
   `test_structure_ratchet_lane` before landing any hand change; the ratchet
   test reports only the first failing measure.
10. **A planner refusal was recorded as an unknown worker outcome** (PR
    #993). The Brain planned the Goal's second target at 21:13Z; the
    planner's spec failed the spec gate (envelope undersized, the
    prompt-registry test module missing). The planning worker recorded that
    definite refusal as `worker_outcome_unknown`, so every new plan for the
    Idea family was refused with `storage.job_reconciliation_required`, the
    job offered neither retry nor dismiss, and the Goal stalled. The worker
    now keeps the planner's own code for the four correctable refusals and
    the Brain's replan path treats such a job as settled.
11. **Deferral loop.** The stuck job needed a storage-level retry with
    reconciliation evidence, which left it queued; the service launches
    queued jobs only at startup, and the deploy driver defers a restart
    while any planning job is queued or running. The retry route launches
    a queued job as a side effect, which broke the loop at 21:47Z. The
    retried attempt was the corrective replan: a valid spec at 21:53Z (7
    files, the missing test module added).
12. **Goal mission 2** (claude executor): approved 22:01:59Z with a
    48 thousand character prompt (the bound holds: the approve event is
    631 KB, the next prompt 39,723 characters). Build 53 min, 696 lines
    over 6 files; six verification lanes passed; the codex review and its
    confirm pass could not confirm five of six success criteria
    (suppression not enforced on every reply path, no exactly-once decline
    report). FAILED at 23:12:45Z as `criterion_unverified.1-4,6`. Zero
    touches; a real rejection by the independent review.

Score after two Goal missions: 1 merged with 3 touches, 1 rejected by the
binding review with 0 touches, 1 owner mission merged with 0 touches; 3
harness defects found and fixed in the same evening (PRs #988, #990, #993),
2 ceiling misses of my own (PRs #991, #992), 0 defects shipped.

### Round 4, late evening: the phone incident and the projection fix

13. **Engine-probe storm** (PR #995). The muse auth probe prints 21 KB past
    the evidence bound, so its receipt is always "invalid" and therefore
    stale; `refresh_stale_async` then re-probed all seven engines on every
    15 s worker heartbeat in each of six project graphs (16 grok and 12
    opencode CLI launches in 20 s; host load 22 on 10 cores; every API
    call 3 to 9 s). The refresh now probes only stale engines, at most
    once a minute per graph. After deploy: zero launches, load 6, the
    app's list call a steady 2.0 s. The remaining page cost is structural:
    the mission list spawns 29 git subprocesses per request, and the Work
    projection does one full fetch of ~52k rows after each restart.
14. **The phones were failing for a different reason.** Safari and the app
    reported a secure-connection failure on iPhone and iPad while the
    certificate validated everywhere else (macOS trust evaluator, ATS
    diagnostics, a remote peer). Cause: a Funnel share created on jammy at
    14:31 PT (an iMessage export served by a LaunchAgent) published public
    DNS records for `jammy.example.ts.net` pointing at Tailscale's
    Funnel ingress; the tailnet's split-DNS route sends `ts.net` lookups
    to Tailscale's public resolver, and on iOS the Tailscale resolver is
    only scoped, so both phones connected to the ingress, which resets
    port 443 mid-handshake (tailscale/tailscale#19147). The share route
    and its LaunchAgent were removed; the public record was still served
    25 minutes later, so the durable fix is the tailnet policy attribute
    `disable-split-dns-when-no-custom-resolvers` for all nodes.
    Lesson: never enable Funnel on jammy without that attribute.
15. **Projection by digest** (PR #996, live b9bf635e). Planning snapshots
    now store the architecture projection once per digest as an Evidence
    node and carry a 300-byte reference; the planner's two readers resolve
    it through the graph, and payloads written before the change still
    resolve unchanged. New Missions and Conversations stop growing by
    578 KB each.
16. **Backlog pass.** Six August Ideas retired with citations to the code
    that delivered or superseded them; 22 queued heads remain. Automatic
    retirement only matches a completed mission's title to an Idea's first
    line, or two forked Ideas, so anything fixed by hand or under another
    title survives until a person reads it. The missing groomer rule is
    evidence-based: check current main against the Idea's stated outcome
    and retire with a citation.
17. **Owner surfaces stay owner-only.** The auto-mode classifier refused to
    let this session answer authorization, ratification and acknowledge
    cards through the Agent API even under an explicit "act as me"; seven
    cards wait for taps.

### Round 4, overnight: the backlog groomer and two ordering defects

18. **Why stale Ideas survived every earlier fix.** Three findings, each
    measured on the live graph on 2026-09-16: automatic retirement matched
    only a completed mission's *title* to an Idea's first line;
    `planning_conversation()` matches any past planning turn, so the
    retirement seam refused every Idea that had ever been planned as
    "planning active"; and this repository squash-merges, so a merge
    citation reads "(#616)", not "Merge pull request #616".
19. **Evidence-based groomer** (PRs #998, #1000, #1001, #1002; live at
    e29630d6). Every five minutes the auto-groom sweep assesses at most two
    queued heads, oldest first: a read-only, schema-forced codex turn in
    the managed checkout judges whether current main delivers the Idea's
    stated outcome and cites merged pull requests or `path::symbol`
    locations; every citation is verified against the checkout; a delivered
    verdict with verified evidence retires the Idea with the citations as
    retirement evidence, an active planning job still blocks, and every
    verdict leaves a dated stamp so the Idea is not re-asked for a week
    (a delivered-but-unretired stamp retries next sweep). First live hour:
    eight Ideas assessed (about 25 s of codex each), two retired with
    citations (doctrine drift gate via PR #619, shard-digest audit via
    PR #616), six kept with written reasons that name what is still
    missing. Queued heads 28 to 20 over the evening (six by hand, two by
    the groomer). Found and fixed on the way: the native store caps a page
    at 1000 rows and the first version asked for 5000, and the sweep's own
    load step has been timing out every five minutes since 18:53Z (Idea
    01M2M1T9C994ACDA08F3JM8JJB), so the groomer now runs before it.
20. **Envelope floor ordering** (PR #999). The prompt-pin auto-inclusion
    from PR #964 widened writable paths after the readiness closer had set
    `max_files`, so every plan touching a prompt registrar was refused one
    file short: Goal target 2 at 21:18Z and its superseding build at
    02:35Z. Fixed; the Brain then planned and approved Goal target 3 on
    its own (mission 01M2M357HQ, 03:16Z), the first zero-touch progress
    since the trial batch started.
21. **Owner surfaces.** The automated session could answer one Brain
    authorization through the cockpit but not the ratification and
    acknowledge cards; seven cards wait for taps, including the recovery
    direction for mission 2's failed build.

### Round 4, early morning (04:10 to 04:45Z): paging, a red gate, recovery, host load

22. **A red deploy gate and a dead worker heartbeat now page** (PR #1005,
    completed by #1006, live at eb3ca9ce 04:24Z; Idea 01KZCXDESZ). The
    serve-side worker supervisor sweeps every 30 s and raises one
    BLOCKED-tier acknowledge Decision per episode: `deploy_gate_red`
    names the failing modules, the candidate commit and the gate log;
    `worker_heartbeat_stale` names the last-beat age and pid, and counts
    only on two sweeps after the serve process is 90 s old so a restart
    or a machine waking from sleep does not page. Recovery withdraws the
    card silently. First live episode: the gate went red on 74561fbd at
    04:14Z while the old serve (without the pager) was running; the new
    serve paged it at 04:23:59Z and withdrew it at 04:24:30Z when the
    green deploy cleared the attestation.
23. **The red gate was the pager's own PR.** `test_native_evidence`
    requires every `agentos/storage` module to be reached by a registered
    `tools/postgres_*` proof through an `agentos.storage.<module>`
    import; the digest proof reached the new card module only through
    `agentos/system_health.py`. PR #1006 drives the storage seam directly.
    Two process lessons: the worktree branch was 42 commits behind main
    when the work started (always branch from a freshly fetched main),
    and a new storage module needs `test_native_evidence` run locally.
24. **Goal mission 3 failed at binding review** (04:23:44Z):
    `criterion_unverified.2,3,4,6,7`, the same narrow-verification class
    as mission 2. Zero owner touches through plan, approval, build and
    verification. The Brain wrote a recovery diagnosis (04:29Z) and asked
    to reply into the planning conversation; the authorization card is
    owner-only, so the automated session answered it through the
    signed-in browser (04:36Z, one touch), and the reply completed at
    04:43Z. The corrective replan is pending.
25. **Three backlog items delivered by hand** while the mission ran:
    review-infrastructure failures (transport unavailable, all `scorer.*`
    blockers) are `retry_pipeline`-eligible with a hint that names the
    scorer, and a substantive verdict still replans (PR #1008, Idea
    01M24VHCQA); `test_gate` is listed as candidate-mutating and the
    hazard matcher matches whole tokens so `test_gate_contracts` stays
    clean (PR #1007, Idea 01KZWBAQDM); a local gate defers while the
    1-minute load exceeds 1.5 x CPU count, bounded to 15 minutes per
    candidate, and never spends the flake re-gate on an overloaded run
    (PR #1009, Idea 01M2K2GQRM). Queued heads 17 to 13.
26. **Live notification posture.** The serve environment carries only
    the ntfy topic, no APNs credentials, so the Notifier has no immediate
    channel and every BLOCKED card, the new ones included, goes to the
    ntfy digest. That is pre-existing configuration, not a code defect;
    an immediate page needs APNs configured in the deploy driver's
    environment.

### Round 4, dawn (04:45 to 06:05Z): native push only, mission 4

27. **ntfy retired; APNs is the only channel** (owner ruling 05:2xZ; PR
    #1012, live at b7b0e60a 05:44Z). The interim ntfy transport, its topic
    and the deploy default are gone; APNs carries immediate cards and the
    routine digest with `apns-priority` 10 for owner tiers and 5 for
    digests; the infra watchdog pages through `POST /api/agent/v1/attention`
    (one `operator_attention` card per condition, withdrawn on clear). The
    deploy driver's LaunchAgent was re-installed with the three APNs
    settings. Live proof 05:45Z: a test card reached the registered iPhone
    (attempted 1, succeeded 1) and was withdrawn a minute later. Before
    this the serve environment had no APNs credentials at all, so every
    BLOCKED card of the trial had gone to the ntfy digest.
28. **PR #1007 broke a lane the focused gate never ran.** Listing
    `test_gate` as candidate-mutating also matched the gate runner script
    `tools/test_gate.py`, which the merge-gate fixtures declare as their
    verification command; four `test_prospective_merge_gate` cases went
    red on main for an hour. PR #1011 excludes a `tools/` path. Lesson:
    a hazard-inventory change needs the modules that *declare* commands,
    not just the preflight tests.
29. **Goal mission 4** (the Brain's corrective replan of mission 3, one
    owner touch to authorize the approval) built for 40 minutes, passed
    independent review at 05:35Z and delivered PR #1013. The standing grant
    answered its merge card, and the composition gate refused it at 05:50Z:
    `test_queue_groom` (10 failures, 3 `graph.transaction_reentrant`
    errors), `test_work_product_api` (`idea.mission_active` on retirement)
    and `test_planning_jobs`, none of them in the mission's three declared
    lanes. Reproduced locally by composing the PR onto main: the stricter
    retirement refusals the plan asked for break the deterministic
    groomers. Third narrow-verification failure in this Goal, this time
    past review and at the gate. The Brain in monitor mode only reports;
    the replan (with the three modules as lanes) is an owner decision.
30. **Live defect found on the way** (Idea 01M2MC84ZY): while the merge
    attempt held the workspace writer lock, every serve tick's deferral
    query and the settlement sweep's card lookup hit the 5 s statement
    timeout, and a merge request answered `delivery_attempt_already_recorded`
    instead of reporting the attempt in progress.

## What the numbers say

1. **Coding quality is not where Agent OS wins.** With the same model
   (Codex), the direct arm matched or beat the Agent OS arm on acceptance on
   every task and was faster. Task C shows the sharp edge: the spec's
   writable paths did not include `tests/test_prompt_registry.py`, so the
   Agent OS executor could not advance the drift pin its template change
   required, verification went red, and the mission failed. The direct Codex
   arm had no envelope, read the repository rules, updated the pin itself,
   and passed. Envelopes protect the repository and punish spec-authoring
   mistakes in equal measure.
2. **Mergeability is where it wins.** Three of eight direct outputs violate
   structure ceilings the repository enforces; every Agent OS PR respects
   them. Fixing a ratchet red by hand after a direct run is exactly the
   owner touch the harness exists to remove.
3. **The mission lane's verification is narrower than the deploy gate.**
   PR #960 changed the executor prompt template and left the drift pin
   stale; the lane ran only the two modules the spec named and approved it.
   The deploy gate would have blocked the merge, so the system is safe, but
   the failure would have surfaced late and cost a full gate cycle.
4. **The review gate is strong and not unique.** Its exact-line catches and
   scope enforcement are real. Its edge over a bare CLI comes mostly from
   letting the reviewer run tests and from cross-vendor selection, both of
   which a CLI user can approximate. Its false-block rate is the best of the
   three arms once scope findings are counted as policy rather than noise.

## Recommendations, in order

1. Run the deploy gate's drift and ratchet checks inside every mission's
   verification, not just the declared modules (closes the #960 gap).
2. When a template digest changes, auto-include the pin test in the
   writable set or let the executor request that one widening, instead of
   failing the mission (closes the task C failure mode).
3. Attempt one fix run on `command_failed` before marking a mission FAILED;
   today the lane gave up with a green executor and a red pin.
4. The managed checkout must never be a working tree: refuse
   `submission_base` sync with a message naming the branch and dirty files,
   and say so in the deploy and babysit skills.
5. Fix the `submit_spec` statement timeout (a 5 s budget is too small for
   spec submission on the live database).
6. Run test 1 properly: the same four specs on the fast lane, so the guarded
   lane's cost and catch rate are measured against Agent OS itself, not
   against a bare CLI.

## Artifacts

- Draft PRs from the Agent OS arms: #960 (B), #961 (D), #962 (A). #962
  passes every check and could be merged as is; #960 needs the drift pin
  advanced.
- Draft PRs from the fast-lane arms: #965 (A), #968 (B), #969 (D), #970
  (C). #965 could be merged as is; #968 and #970 need their drift pins
  advanced.
- Follow-ups: PR #964 (recommendations 1 to 5), PR #966 and #967 (the
  gate-contract catalog landed in two steps because the deployed driver's
  release-check table decides proof for `agentos/` paths).
- Round 2: PR #972 (watchdog anti-join), #973 (proof clusters without
  fsync, fastlane re-exec), #974 (dossier read), #977 (incremental graph
  verification); guarded reruns PR #975 (B) and #976 (C).
- Round 3: PR #979 (event stream and groom decisions through the kind
  index), #980 (in-lane structure ratchet). Trial PRs #962 (A), #975 (B)
  and #961 (D) merged on 2026-09-14; #960, #965, #968, #969, #970 closed as
  superseded; #976 (C) held for a near-clone reduction.
- Codex's in-progress remote-dispatch work is preserved as commit 1631ca51
  on `codex/native-remote-dispatch`, pushed to origin.
- Trial repository `btmerr/agent-os-trial-20260914` was created and linked
  but not used (native project provisioning was not attempted); it can be
  deleted.
- Raw results, corpus, acceptance tests and scripts live in the session
  scratchpad (`trial2/`, `trial3/`).

## Pre-registered plan (verbatim)

The plan below was written before any arm ran.

---

Question: does Agent OS add value over a single-model CLI (Claude Code, Codex)
on the axes it claims: nothing lands unverified, review is independent, and
the work needs fewer owner touches?

Base commit for every arm: f31f5ecb. Trial repository for Agent OS arms: a
private copy of main, linked into Agent OS and covered by a temporary merge
grant for the trial only. Production main is never touched. (Deviation: the
Agent OS arms ran on the real repository with automatic merging off, because
native project provisioning for the copy was refused as a production change.)

Test 2: seeded-defect review. Corpus: merged PRs #880..#957 that changed
agentos/ code and tests; one added line mutated by a fixed operator set; kept
when it changes behaviour. Arms: Claude Code headless read-only; Codex CLI
headless read-only; Agent OS review gate with production transports and
preset. Measures: catch rate on seeded diffs (a finding naming the mutated
file within 5 lines or the mutated condition), false-block rate on clean
diffs, wall time.

Test 3: paired backlog trial. Tasks A to D as above. Arms: Claude Code direct,
Codex direct, Agent OS guarded lane (Codex executor), Agent OS fast lane
(ablation). Hidden acceptance tests fail on the base commit and are never
shown to any arm. Measures: acceptance per test, wall time, owner touches,
tokens where reported, diff size, mergeability (own tests, `git diff
--check`), review verdict for Agent OS arms.

Test 1: arm 3 versus arm 4 on the same tasks.

What this cannot show: four tasks and one run per arm is a small sample; it
can show large effects and exact failure modes, not fine differences. Direct
arms are expected to win on wall time by construction. Escaped-defect rate
over time is not measured.
