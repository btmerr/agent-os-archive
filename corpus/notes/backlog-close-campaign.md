# Backlog-close campaign (2026-07-20)

Status: **retired campaign**

The graph has replaced this point-in-time checklist. Do not reopen or retire
Ideas from the lists below without reading their current graph heads.

Owner order (verbatim): "close the entire backlog before you talk to me again."
Preceded by: "focus on product not on bullshit."

Objective: every one of the 147 open graph Ideas reaches a terminal
disposition — MERGED work, or RETIRED with a recorded reason and a pointer to
its durable source. No parked/limbo items left. No status chatter to Brian
until done; final report only.

## Doctrine

- The graph backlog holds ACTIONABLE work only. Epics behind gates with no
  date (E01 sandbox → public release, E12 enterprise) retire with a pointer to
  corpus/reviews/2026-07-brutal/tasks.ndjson — nothing is lost, re-import when
  the gate opens.
- Duplicates/already-fixed retire citing the commit/PR/AR item that closed them.
- Real work consolidates: one mission closes MANY ideas (idea ids named in the
  mission goal). Lanes chosen to avoid service.py lease collisions where
  possible; service.py work batches into few sequential missions.
- Owner-decision items: under this delegation I decide, record a graph
  Decision with rationale, and flag vetoability in the final report.
  AR-2 concurrency: DECIDED — optimistic admission direction adopted for
  AOSV1-030's eventual implementation; tonight we live with pessimistic
  leases and consolidate around them.
- Enforcement-layer changes (service.py authority code) go through the
  PIPELINE with cross-review — no more direct pushes to that layer (AR-9).

## State (update at every checkpoint)

- [x] Inventory: 147 items. Dumps: scratchpad backlog-full.json / backlog-texts.txt.
- [x] Wave R DONE: 129 retired with per-item reasons (106 bulk: E01/E05-E12
      epics, wishlist-17, AR-12-fixed; 20 MISC; AR-2 decided+retired, AR-7
      prereq-blocked, M-h2 owner-blocked-on-another-repository-#233). AR-2 direction
      recorded as graph decision memory 01KXYXEY7X (optimistic admission;
      vetoable).
- [x] Wave 2 SUBMITTED — 11 consolidated missions cover the 18 open items;
      planning jobs: M-A 5c63539e (AR-1+029/033 slices, codex) · M-B 2c53dd55
      (AR-5+AR-11, codex) · M-C 3bc268b1 (AR-8+AR-9, codex) · M-D 096d07ea
      (AR-6+092 kernel, codex) · M-E1 601e6bf0 (AR-4, claude) · M-E2 630e1a63
      (AR-3, claude) · M-E3 93c3070f (command-center cockpit + DS2.0
      migration, claude) · M-F 91e4840e (5 iOS ideas, codex) · M-H 966395a2
      (2 docs ideas, opencode/deepseek) · M-I 9e3b2c8c (AR-10, kimi) ·
      M-G ab41ac72 (2 ui-forge ideas, codex, draft PR).
- [ ] Gate specs as they arrive → approve (digest+base) → ALWAYS kick
      start_run after approve (bare-APPROVED strands until M-A merges).
- [ ] In-flight: PR 67 hashing (CI red — test-layer fix allowed, enforcement
      edits NOT); git-inspection-v3 01KXYQSZHG running; chunking-v3
      01KXYGCZV2 retried, queued.
- [ ] On each mission merge: retire its constituent ideas citing the PR.
- [ ] Final verification: open backlog == 0 → single report to Brian
      (shipped/retired/decided; AR-2 veto pointer; PR 66/67 links).
- Remaining open (18): AR-1,3,4,5,6,8,9,10,11 · iOS x5 (incl APNs 01KXVWGK09)
      · ui-forge x2 · docs x2 (roadmap 01KXVTBEXC, DESIGN_SYSTEM 01KXVWGJY5)
      · web-migration 01KXVWGJRF.

## Retirement rules (recorded per item)

R1 E12/P3 enterprise (098-100) + E11 items superseded by AR-6/AR-8 →
   "enterprise/multi-user scope; solo-operator product; source retained in
   corpus/reviews/2026-07-brutal; re-import at productization."
R2 E01 sandbox dozen + post-r1 → "parked behind R1-public gate with no date;
   source retained in the review library."
R3 wishlist (17) → per-item read; default "wishlist without owner pull."
R4 duplicates/already-fixed → cite closer (e.g. AR-12 → root-caused, commit
   13cde46; cold-start dispatch idea → AR-1).
R5 superseded by merged work → cite PR.

## Log

- 2026-07-20T~04:30Z campaign start.

## Freeze checkpoint (2026-07-20 ~19:20Z, owner order: finish in-progress, no new work)

PARKED: AOSV1-040 chunked review (mission 01KY0CD235, RECOVERY_REQUIRED after
verification fix-exhaustion across SIX spec versions). Judgment: the mission is
too large as specified — repeated convergence failure is the signal, not bad
luck. Post-freeze re-scope: deliver agentos/chunking.py + tests standalone
first; overseer/service integration as a second mission. Do not replan v7 as-is.

Still finishing under the freeze: E3v7 cockpit (running), claim-linter
(running), then queued: E2v4 queue legibility, M-E1v3 recovery, engine-health
PR 79 merge, APNs-v2, docs-v3, prompt-convergence, skillscan-v3.
Owner's next phase (do NOT start until told): major design revamp of web+iOS,
consumer-grade docs, internal technical docs site.

## Post-freeze queue (owner to reopen; do not start)

1. Fix-budget fairness: verification runs once on the BASE commit and diffs
   failure sets — pre-existing base failures classify as infra (free), never
   charging a mission's fix budget for main's breakage (2026-07-20 incident:
   an owner-provisioning commit broke one parity test and five missions
   exhausted budgets on it).
2. Common-cause alarm: the same failing test across >=2 missions' verifications
   raises ONE "gate broken" attention item instead of N quiet exhaustions.
3. AOSV1-040 chunking re-scope (module first, integration second) — retried
   under the fixed gate first; re-scope only if it exhausts again on its own
   failures.
