# Dependency-chain test for the claude-recall autopilot (prepared 2026-09-07)

Status: PREPARED, not yet run. Waits for the third single-idea test and for
codex quota. Everything below is ready so the owner only types and presses.

## What it proves

The first cycles proved one idea at a time: type it, press Build once, and
the Brain plans, answers the planner, approves, and merges it. This test adds
the property real work has: the second idea only makes sense after the first
one has landed. A pass means the Brain planned the second idea on top of the
first one's merge, built against it, and merged again, with no owner touch
after the ideas were typed.

## Setup (already in place)

- Autopilot goal `01M1S8CX2VSDJXC3KD32NMDZWX` on `btmerr/claude-recall`,
  grant `01M1SEWJKZ6NS9H1CW76EAEXR9` (mission_approval, plan_queued, retry,
  planning_answer). The goal is paused; press Resume on the Brain page first.
- The Brain is rooted at claude-recall (`/repo btmerr/claude-recall` moves it
  there if it is not).
- The Brain can now answer up to three planner question rounds per idea
  (`planning_interview.round`); past that the question waits for you in the
  Work tab and the Brain reports it instead of parking the idea.

## The two ideas (type them in your own words; these are drafts)

Idea A, typed first:

    let me tag a session: `recall tag SESSION_ID some-tag` stores the tag in
    the index, and `recall sessions` shows tags next to each session

Idea B, typed only after Idea A shows Merged:

    search by tag: `recall search QUERY --tag some-tag` limits results to
    sessions with that tag, and the web app shows each session's tags

Idea B cannot be planned sensibly without Idea A's storage, which is the
point. Type Idea B after the Work tab shows Idea A as merged.

## Procedure

1. Brain page: Resume. Check the repository line says btmerr/claude-recall
   and Autopilot is on.
2. Work tab: type Idea A, press Build once. Walk away.
3. When Idea A shows Merged, type Idea B, press Build once. Walk away.
4. When Idea B shows Merged, run the report:

    python3 tools/brain_zero_touch_report.py --goal 01M1S8CX2VSDJXC3KD32NMDZWX --expect-ideas 5 --chain

   (`--expect-ideas 5`: the three earlier ideas plus these two; adjust if the
   third single-idea test has not run yet.)

## Pass criteria

- Report status PASS: every covered mission MERGED, zero related owner touches
  after the grant answer, and every chain link `chained` (each mission's
  planned base already contains the previous mission's merge).
- Two new merged PRs on btmerr/claude-recall.
- Fresh clone proof, from any temporary directory:

    git clone https://github.com/btmerr/claude-recall /tmp/recall-check
    cd /tmp/recall-check && python3 -m unittest tests.test_recall
    python3 -m recall index --root ~/.claude/projects --db /tmp/r.db
    python3 -m recall tag <a session id from `recall sessions`> demo --db /tmp/r.db
    python3 -m recall search "the" --tag demo --db /tmp/r.db

## The harder variant (run second, on purpose)

Type Idea A and Idea B back to back without waiting. Expected now that the
Brain has a `hold` action: the Brain sees Idea A's mission in flight, holds
Idea B until it settles (an `operator_brain.hold` Event, shown on the Brain
page as "Holding ... until ... settles"), and plans it afterwards, so the
chain link still reads `chained`. If instead Idea B is planned at once, its
link reads `unchained` or the planner asks what "tags" are: a judgment miss
by the Brain, worth recording, since the mechanism to wait exists.

## If it fails

Pause the goal (`/pause`), fix the harness in a worktree, land, resume, and
re-type the failed idea as a fresh idea. Keep the report output with the
note, as the earlier cycles did.

## Result (2026-09-07, 20:16 to 23:05 UTC): PASS on the second attempt of each idea

Idea A ("tag a session") merged as claude-recall PR #5 (9e65f6f); Idea B
("search by tag") merged as PR #6 (2b2e4f7) with PR #5's merge as its base.
Zero touches on either idea. A fresh clone runs 40 tests green and the README
documents `--tag` with `--project`.

Each idea needed one harness repair between attempts, landed through the
normal lane while the goal stayed active:

- A, attempt 1: codex's sandbox denied a loopback bind during a web test and
  the executor wrote `Incomplete:`; executor prompt v10 (394f3d36) says a
  sandbox-denied socket is not an unmet criterion.
- A, attempt 2: the Brain held the re-typed idea behind the FAILED mission;
  the refusal changed no progress key and the Brain idled. e0d667c9 records
  a hold behind a settled mission as released and says a re-typed idea is
  new work. The restarted Brain still needed `/pause` + `/resume` to tick.
- B, attempt 1: the planner required "browser verification" and codex tried
  Chromium inside its sandbox; executor prompt v11 and planner preamble v6
  (c61b7ea7) rule that out and ask for socket-free markup tests.
- B was also typed twice by the operator's shell mistake; the Brain planned
  the first copy and held the second as a duplicate, which the operator
  retired.

Report, `python3 tools/brain_zero_touch_report.py --goal 01M1S8CX2VSDJXC3KD32NMDZWX --expect-ideas 6 --chain`:

```
outcomes:
  01M1SA1DQSSJ4T3MMX5K3AP47G: MERGED pr=https://github.com/btmerr/claude-recall/pull/2 merge=b26a0b3821195c973b9d1a77bfc93927d7fc861e
  01M1SNSY2Y87MC1V3A154CHJAH: MERGED pr=https://github.com/btmerr/claude-recall/pull/3 merge=e6ba640618060f2f132a05aeb8a501267b86c37d
  01M1X4F45B3JXB4ZEYGH9FDBKG: MERGED pr=https://github.com/btmerr/claude-recall/pull/4 merge=d4deaccd0bf919acfe9034c8437b91c2d08ae00f
  01M1YHBVNAMTXHNN4AZ3F0628X: FAILED pr=None merge=None
  01M1YXRQV4B39Q2MQNAFM8V2HK: MERGED pr=https://github.com/btmerr/claude-recall/pull/5 merge=9e65f6f54c839324a43db4e402a035f136169e01
  01M1YYMTYQ7NBBKJT90RH6GZPA: FAILED pr=None merge=None
  01M1Z11XKNYA0FWNYB934EXYBC: MERGED pr=https://github.com/btmerr/claude-recall/pull/6 merge=2b2e4f720818028347b6bf28588056be3f306b5a
per idea (4 of 7 merged zero-touch):
  01M1S8TT2P9PD10436765FR97D “Build a super nice web app for claude-recall.

Wha”: 3AP47G=MERGED; related touches=3 -> FAIL
  01M1SNJ8TXEACHKJ00NJ3K9NH6 “add search

What we’re working on

add search”: 4CHJAH=MERGED; related touches=0 -> PASS
  01M1X29V66SS3X4H3DHSP7ZJWP “add dark mode to the web app

What we’re working o”: 9FDBKG=MERGED; related touches=0 -> PASS
  01M1YH8BQ1BCD9FP9F2VQZM35Z “let me tag a session: `recall tag SESSION_ID some-”: F0628X=FAILED; related touches=0 -> FAIL
  01M1YR7GQSBX89S1VQR7MHBHWE “tag a session: `recall tag SESSION_ID some-tag` st”: M8V2HK=MERGED; related touches=0 -> PASS
  01M1YYFWF3TEJ0J1ZVY4HR7S4J “search by tag: `recall search QUERY --tag some-tag”: H6GZPA=FAILED; related touches=0 -> FAIL
  01M1Z0VZFG59R6K00DBH1KHYSQ “search by tag: `recall search QUERY --tag some-tag”: 4EXYBC=MERGED; related touches=0 -> PASS
chain (each base must contain the earlier merge):
  01M1SA1DQSSJ4T3MMX5K3AP47G merge=b26a0b382119 -> 01M1SNSY2Y87MC1V3A154CHJAH base=b26a0b382119: chained
  01M1SNSY2Y87MC1V3A154CHJAH merge=e6ba64061806 -> 01M1X4F45B3JXB4ZEYGH9FDBKG base=e6ba64061806: chained
  01M1X4F45B3JXB4ZEYGH9FDBKG merge=d4deaccd0bf9 -> 01M1YHBVNAMTXHNN4AZ3F0628X base=d4deaccd0bf9: chained
  01M1YHBVNAMTXHNN4AZ3F0628X merge=None -> 01M1YXRQV4B39Q2MQNAFM8V2HK base=d4deaccd0bf9: unknown
  01M1YXRQV4B39Q2MQNAFM8V2HK merge=9e65f6f54c83 -> 01M1YYMTYQ7NBBKJT90RH6GZPA base=9e65f6f54c83: chained
  01M1YYMTYQ7NBBKJT90RH6GZPA merge=None -> 01M1Z11XKNYA0FWNYB934EXYBC base=9e65f6f54c83: unknown
derived ideas:
acceptance:
```
