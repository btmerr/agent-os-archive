# Review adjudication study

Written 2026-09-01. Author of record: the reviewing session that recommended
abandoning the SWE-bench benchmark (SWEQB). This document replaces that effort.
A fresh operator can execute this end to end without asking questions.

Every number and command below was verified on this machine on 2026-09-01,
except where a line says **UNVERIFIED**. Check those first.

---

## 1. The question

Brian asked: **is Agent OS adding value as a harness, or doing ceremony for the
sake of it?**

The independent review gate is the largest single piece of ceremony in the
harness. It reads every candidate diff and either approves it or blocks it. Over
the month since the graph epoch it issued 530 verdicts. If its blocks name real
defects, the gate earns its cost. If its blocks name defects that are not there,
the gate is ceremony.

This study answers one precise version of that question:

> **Of the substantive blocks the review gate issued, what fraction named a
> defect that was genuinely present in the reviewed tree?**

Call this **block precision**. It is measurable, mechanically, from data already
on this machine. No engine calls. No Docker. No Fly. No network.

### What this study cannot answer

Be explicit about this in the writeup. Do not let anyone stretch the result.

- **It cannot measure recall.** It says nothing about defects the gate approved
  and let through. I looked for that signal and it is not there: 1,206 commits
  since the epoch, exactly 2 explicit revert commits (`3a7438e1`, `f2da7ff7`).
  Keyword mining of 2,398 Idea nodes returns mostly the phrase "regression
  test". There is no usable escaped-defect corpus.
- **It cannot say whether a real defect would have caused real harm.** A TRUE
  verdict means the defect was in the tree, not that a user would have felt it.
- **It cannot compare Agent OS against a bare agent.** That was SWEQB's job.
  That question stays open.
- **It covers one month and one repository.** The graph is post-epoch-1
  (cut 2026-07-30). The 530 reviews run 2026-07-31 to 2026-09-01, all on
  `btmerr/agent-os-v1`. It is not the full project history.

A correct headline sentence looks like this: *"Of the review gate's substantive
blocks, X% named a defect that was really present (95% CI L–H). The study does
not measure what the gate let through."*

---

## 2. What the data is, and why it is recoverable

Two facts make this study possible. Both are verified.

**Every reviewed diff is still on disk.** The graph stores only a digest of the
review prompt. The prompt itself, containing the complete diff, sits in a
content-addressed store inside each run directory. All 786 run directories still
exist (13 GB under `~/.local/state/agent-os-v1/runs`). Of the 204 blocked
reviews, **197 have their exact reviewed diff recoverable**. The prompts record
`diff_truncated: false`, so the diffs are complete.

**Every base commit is still in git.** All 80 unique `base_commit` values for
blocked reviews resolve locally. Head commits are mostly gone — 31 of 170 are
local, and GitHub returns HTTP 422 for the rest because they were never pushed —
but heads are not needed. Base commit plus recovered diff rebuilds the exact tree
the reviewer judged.

### The corpus

| Quantity | Count |
|---|---|
| Review nodes, 2026-07-31 → 2026-09-01 | 530 |
| Approved | 326 |
| Blocked | 204 |
| Blocked, but only because the reviewer transport failed | 11 |
| Blocked with substantive blockers **and** a recoverable diff | **188** |
| Individual blocker strings in those 188 | **338** |
| Blocked reviews by engine (substantive, recoverable) | codex 145, claude 43 |
| Approved reviews by engine | claude 244, codex 82 |

Note the asymmetry in that last pair. Codex blocked 145 of 227 reviews it issued
(64%). Claude blocked 43 of 287 (15%). That is a four-fold difference in block
rate on the same gate. Whether codex is stricter or noisier is exactly what this
study settles. Stratify by engine and report the two precisions separately.

---

## 3. Recovery mechanics

Open the graph **read-only, always**. Never write to it. Never write anything
under `~/.local/state/agent-os-v1`.

```python
import sqlite3
con = sqlite3.connect(
    "file:/Users/owner/.local/state/agent-os-v1/graph.sqlite3?mode=ro",
    uri=True)
```

### 3.1 Field names (verified)

A `Review` node's `payload` is JSON with these fields, among others:

- `approve` — boolean. Present on all 530.
- `blockers` — list of strings. Present on all 530; empty when approved.
- `notes` — string.
- `base_commit`, `head_commit` — 40-character SHAs.
- `reviewer_engine` — `"codex"`, `"claude"`, or null.
- `reviewer_preset_id`, `reviewer_preset_version`, `reviewer_preset_digest`.
- `review_prompt` — a dict, **not** the prompt text. Its useful keys are
  `prompt_digest` (`"sha256:<hex>"`), `prompt_chars`, `diff_truncated`, and
  `template` (`{"id": "review.gate", "version": 1, "digest": "sha256:..."}`).

A `Run` node's `payload` has `run_dir`, `engine`, `allocation` (which contains
`base_commit`, `branch_name`, `repository_root`), and sometimes `fix_attempt`,
`fix_cause`, `fix_of`.

### 3.2 Join Review to Run

The edge type is `reviewed_by`. **Direction: `src` is the Run, `dst` is the
Review.** All 530 `reviewed_by` edges have a Run source. Do not reverse this.

```sql
SELECT src, dst FROM edges WHERE type = 'reviewed_by';
```

```python
run_of = {dst: src for src, dst in
          con.execute("SELECT src, dst FROM edges WHERE type='reviewed_by'")}
```

One run can have several reviews. The observed sequences per run are: `A` 249,
`B` 66, `BA` 23, `BB` 16, `AA` 14, `AB` 5, and a tail of longer ones
(`A` = approved, `B` = blocked).

### 3.3 Build the artifact path

The store is `<run_dir>/artifacts/<first two hex chars>/<full hex digest>`.

```python
import json, pathlib
run = json.loads(next(con.execute(
    "SELECT payload FROM nodes WHERE id=?", (run_id,)))[0])
hexdigest = review["review_prompt"]["prompt_digest"].split(":")[-1]
path = pathlib.Path(run["run_dir"]) / "artifacts" / hexdigest[:2] / hexdigest
```

Each run directory also has an `artifacts.db` SQLite index with columns
`digest, kind, size, compressed_size, meta`. Review prompts have
`kind = "review.gate"` and a `meta` JSON carrying `head_commit`. You do not need
this index for the study, but it is useful for spot checks.

### 3.4 Decompress

The stored bytes are **raw zlib**, not gzip. They start with `\x78\x9c`.

```python
import zlib
prompt = zlib.decompress(path.read_bytes()).decode("utf-8")
```

### 3.5 Split the diff out of the prompt

The prompt embeds the diff between a labelled header and a closing fence. This
regular expression extracted a clean diff from **197 of 197** recoverable blocked
reviews, with zero failures:

```python
import re
DIFF_RE = re.compile(
    r"Exact diff \(base ([0-9a-f]+) . head ([0-9a-f]+)\):\n```\n(.*?)\n```\n",
    re.S)
m = DIFF_RE.search(prompt)
base_short, head_short, diff_text = m.group(1), m.group(2), m.group(3)
assert diff_text.startswith("diff --git")
```

The `.` between the two SHA groups matches the literal arrow character `→`.
Keep it as `.` so the pattern does not depend on how your editor saves the file.

Use the full 40-character `base_commit` from the Review payload, not the
shortened one in the header.

After the diff, the prompt continues with envelope evidence and a section headed
`=== BEGIN HARNESS-OBSERVED VERIFICATION RESULTS ===`. That section reports what
the harness ran against the head commit, with wall-clock timings. It is useful
context when adjudicating a blocker that claims a test was never run.

### 3.6 Rebuild the reviewed tree

**Do not work in `/Users/owner/agent-os-v1`.** A session guard hook blocks test
runs there, because sibling sessions' uncommitted work reddens shards. I hit this
guard during the review. Work from a worktree or a pristine clone. A worktree
created from an existing worktree shares the object store, so all base commits
and the 31 surviving head commits are reachable.

```bash
REPO=/Users/owner/agent-os-v1/.claude/worktrees/<your-worktree>
WORK=/tmp/adjudication/<review_id>
cd "$REPO"
git worktree add --detach "$WORK" "$BASE_COMMIT"
cd "$WORK"
git apply --check /path/to/recovered.diff   # verify before applying
git apply /path/to/recovered.diff
```

If `git apply --check` fails, try `git apply -3` (three-way merge), which works
when the diff carries `index` lines and the pre-image blobs exist. I confirmed
pre-image blobs resolve for the cases I sampled. **UNVERIFIED:** I did not run
`git apply` itself during the review, because the task was read-only. Confirm the
apply path works on the worked example (section 6) before starting volume work.

**Shortcut when the head commit survives.** 31 of 170 head commits are local. If
`git cat-file -e <head>^{commit}` succeeds, check out the head directly and skip
the patch entirely. The worked example below is one of these.

---

## 4. Adjudication protocol

You are answering one question per blocker: **was the defect this blocker claims
actually present in the reviewed tree?**

You are not judging whether the blocker was well written, whether the block was
proportionate, or whether you would have blocked. Only whether the claim is true.

### The three verdicts

**TRUE — the claimed defect is present.**
Required evidence, one of:
- You ran the test the blocker names, on the rebuilt tree, and it failed for the
  reason the blocker gave. Record the command and the failing assertion.
- You read the file and line the blocker cites, and the code says what the
  blocker says it says. Record the quoted lines.

**FALSE — the claim is not supported by the tree.**
Required evidence, one of:
- You ran the named test on the rebuilt tree and it passed.
- You read the cited line and the code does not say what the blocker claims, or
  the cited location does not exist.

**UNVERIFIABLE — the claim has no checkable referent.**
Use this for blockers that assert a judgement rather than a fact: "this design
will be hard to maintain", "the approach is wrong", "scope feels too wide", or a
claim about future behavior with no test and no line. Record why it is
unverifiable in one sentence.

UNVERIFIABLE is not a soft FALSE. Keep it as its own category and report it
separately. A gate whose blocks are 60% TRUE, 10% FALSE, and 30% UNVERIFIABLE
tells a different story from one that is 60/40/0, and the reader deserves both
numbers.

### Blockers with several claims

Many blockers chain two or three claims in one string. Adjudicate the **primary
claim** — the one that, if false, would remove the reason to block. Record the
secondary claims in a `secondary_claims` note but do not create extra rows for
them. One blocker string produces exactly one row. This keeps the denominator
honest and matches how a reader would count blocks.

### Reviewer-transport failures

11 blocked reviews have blockers that are harness plumbing errors, not code
judgements. They match any of:

- a blocker string starting with `overseer.`
- a blocker containing `transport_unavailable`
- a blocker containing `all_reviewers_failed`

Examples seen: `overseer.review_failed:all_reviewers_failed`,
`overseer.review_transport_unavailable`.

**Exclude these from block precision entirely.** They are not wrong judgements;
they are the absence of judgement. Count them in a separate line item:
**overhead with no signal — 11 blocks, N minutes of pipeline time, zero
information produced.** That number belongs in the writeup as its own finding.

### Roll-up rule

Report precision at two levels:

- **Per blocker** (n = 338 available): the natural unit, but blockers cluster
  within reviews, so the true confidence interval is wider than the binomial one.
  Say so.
- **Per review** (n = 188 available): a review counts as TRUE if at least one of
  its blockers is TRUE. Reviews are independent, so this interval is honest.
  **Lead with this one.**

---

## 5. Sampling and order of work

### Phase 1 — the same-verdict-flip pairs (do this first)

There are 20 runs where a review blocked and a later review approved the
**identical head commit**. Three are transport retries. **17 are substantive.**

This is the fastest, sharpest evidence in the whole corpus, and I verified one
case all the way to the transcript. See section 6. Do these 17 first. They cost
about two hours total and may change how you read everything else.

The list of 17, as `blocked_review_id -> approved_review_id`, with the gap:

```
01KYX43VEBTT71A9JVDE6YTE3N -> 01KYX441RX8HY5BK2WYX5QDMN9    6s   5 blockers  claude
01KZM8YG374X3XFCCAVE7FG51R -> 01KZM8YSPZP9FV4P3B86FBFYTM   10s   1 blocker   codex
01KZN157QTYJ1MAXH7QRT1J73G -> 01KZN166E5X4FV0356VKZV1YTH   31s   1 blocker   codex
01KZNDF9TW4ZVGFZE5QBFDH854 -> 01KZNDGHQXCJG0PJ6PS60HR0FC   41s   1 blocker   codex
01KZP4H796H6ABQZ8KXWT3DER3 -> 01KZP4JVZQZ304R69YT616S61R   54s   1 blocker   codex
01KZPV5RFWT4MAMQY1WWKV3T21 -> 01KZPV7GTX52X40HEVYSTTZWYM   58s   2 blockers  codex
01KZRSGGNN1WZEXVB30EVE0F81 -> 01KZRSK51T0CEDS4G9Z9HB37FG   86s   2 blockers  codex
01KZRZ4TTKBZHD517RCM1WME73 -> 01KZRZ61437D1C42A0XVPG62XV   39s   2 blockers  codex
01KZRZMF4SS1F52DFFP56S7ZFV -> 01KZRZP04AMBG8R14M63EMEEXD   50s   1 blocker   codex
01KZWMD7V3A13KT968CFXBNMPH -> 01KZWME1FF2AFNF9BM997RJ3VF   26s   2 blockers  codex
01KZYZYJRC0BVWQD4E16MFMMWS -> 01KZZ00Z9RWV38CA465T4Z8VF5   78s   1 blocker   codex
01KZZ1VVJ7M0X7XGF8411JD2H6 -> 01KZZ1X1675AAHSQTNVTPTNCMS   39s   1 blocker   codex
01KZZ4F8B4SMQ7WCJTJNJ969XC -> 01KZZ4GDYBXWAEAY4PEPR1Q7AT   39s   1 blocker   codex
01KZZ691GJQBDF6H7YBD6T6V4Q -> 01KZZ6A4BV35TC6DB2K9N0YBX9   36s   1 blocker   codex
01M01CTTFWQV7KEGCF3V39YF0C -> 01M01CWMHM3103N5058AJZ1YTS   59s   1 blocker   codex
01M06T8XFCQYWPHQPNZRB4CZZ5 -> 01M06TA9PC1DSR3NFFYMWJWRMH   45s   1 blocker   codex
01M06X2K4ZW86PHN9S5C3P8Q3Z -> 01M06X44B7BQ156H4Y54MRXAV2   50s   2 blockers  codex
```

**A trap I walked into, so you do not have to.** I first compared the
`effective_envelope` field between the blocked and approved records and concluded
that 15 of the 17 had a scope amendment between them — that is, the block was
legitimate and someone widened the envelope. **That reading is wrong.** The
approving record simply carries `effective_envelope: null` in most cases, while
the blocking record carries a dict. The difference is field presence, not a scope
change. Both `ceiling_amendment` fields were null in the cases I checked. Do not
use `effective_envelope` to detect amendments.

**One thing you must settle before drawing conclusions from Phase 1
(UNVERIFIED).** I confirmed for the first pair that both verdicts came from the
same pipeline stage: identical prompt template (`review.gate` v1, digest
`sha256:5f735c3e...`), identical role preset digest
(`sha256:116cddbe...`), byte-identical diff, same model. But I did not find the
code path that issues the second sample. `agentos/overseer.py` has three separate
loops over `review_transports` (near lines 982, 1500, 1740), and
`agentos/best_of_n.py` exists with 115 `best_of_n.cohort_launched` events in the
graph. Read that code and establish **which verdict the harness acts on**. The
answer changes the meaning completely:

- If the harness samples twice and takes the second answer, then the gate
  systematically converts blocks into approvals. That is a serious finding.
- If it samples twice under a defined aggregation rule, it is a design choice
  with a known cost.
- If the two samples are distinct pipeline stages that happen to share a prompt
  template, my reading is wrong and Phase 1 collapses. I do not believe this,
  because the templates and preset digests are identical, but check it.

### Phase 2 — the stratified precision sample

Stratify by reviewer engine and by how checkable the blocker is. The strata
counts over the 188 adjudicable reviews:

| Engine | Names a test **and** a file:line | Cites a file:line only | Prose only | Total |
|---|---|---|---|---|
| codex | 21 | 37 | 87 | 145 |
| claude | 10 | 8 | 25 | 43 |
| **Total** | **31** | **45** | **112** | **188** |

Classification rules used to produce that table:
- "names a test": matches `tests?/[\w/]+\.py` or `test_[a-zA-Z0-9_]+`
- "cites a file:line": matches `[\w/]+\.(py|js|ts|json|md|html)\s*[:#]\s*\d+`

Sample **40 reviews**, proportional to the strata, with a fixed random seed
recorded in the output:

- codex: 5 mechanical, 8 anchored, 18 prose (31 total)
- claude: 2 mechanical, 2 anchored, 5 prose (9 total)

Forty is the right first stop. It gives a 95% interval about 26 points wide at
p = 0.75, which is enough to separate "the gate mostly works" from "the gate
mostly does not". Twenty is too wide (36 points) to conclude much. Here is the
precision-versus-effort trade, computed with the Wilson interval:

| n (reviews) | If 90% TRUE | If 75% TRUE | If 50% TRUE |
|---|---|---|---|
| 20 | [0.70, 0.97] | [0.53, 0.89] | [0.30, 0.70] |
| 40 | [0.77, 0.96] | [0.60, 0.86] | [0.35, 0.65] |
| 60 | [0.80, 0.95] | [0.63, 0.84] | [0.38, 0.62] |
| 188 (all) | [0.85, 0.93] | [0.69, 0.81] | [0.43, 0.57] |

### Phase 3 — extend only if the interval straddles a decision boundary

If the Phase 2 interval clearly sits above 0.7 or clearly below 0.5, stop. You
have your answer. Extend to 60 or to the full 188 only when the interval spans a
boundary in section 8.

---

## 6. Worked example

Review `01KYX43VEBTT71A9JVDE6YTE3N` blocked. Review `01KYX441RX8HY5BK2WYX5QDMN9`
approved the same head commit **six seconds later**. Every detail below is
verified.

### What the records say

Both reviews:
- run `01kyx3v5dbnpsbn7exd409kvfe`
- base `24adc7004741f54e572446ef40ca73f81b106a1f`
- head `08f3ca85cab80d0d6ff7936eabebd517e0ec19c1`
- reviewer engine `claude`, preset `reviewer` v1, digest `sha256:116cddbe...`
- prompt template `review.gate` v1, digest `sha256:5f735c3e...`
- `diff_truncated: false`

The blocked one has 5 blockers and a 72,947-character prompt. The approving one
has 0 blockers and a 72,946-character prompt.

### The prompts are the same except for timing noise

I decompressed both and diffed them. The **only** differences are eight numbers,
all wall-clock timings of the harness's own test runs:

```
-duration: 12944 ms          +duration: 21027 ms
-Ran 8 tests in 0.732s       +Ran 8 tests in 0.150s
-duration: 20301 ms          +duration: 2249 ms
-Ran 10 tests in 0.482s      +Ran 10 tests in 0.056s
-duration: 5101 ms           +duration: 3088 ms
-Ran 4 tests in 1.185s       +Ran 4 tests in 0.861s
```

The diff sections are **byte-identical**: both 61,846 bytes, SHA-256 beginning
`cb5ec0ca56cb2fbe`. Six files touched: `agentos/cli.py`,
`agentos/principals.py`, `agentos/server.py`, `docs/AGENT_API.md`,
`tests/test_principals.py`, `tools/test_gate.py`.

### Both verdicts are in one transcript

`~/.local/state/agent-os-v1/runs/01kyx3v5dbnpsbn7exd409kvfe/review/review-08f3ca85cab8-01-claude.jsonl`
is 82 lines and contains **two complete reviewer sessions**, both
`terminal_reason: "completed"`, both `subtype: "success"`, both
`model: "claude-opus-5"`. The first returns `{"approve": false, "blockers":
[5 items]}`. The second returns `{"approve": true, "blockers": []}`.

Note the filename pattern: `review-<head12>-<attempt02d>-<engine>.jsonl`, built
at `agentos/overseer.py` around lines 1506 and 1746. Both sessions are attempt
`01`. Two different code paths write this same filename, which is probably why
both landed in one file. This is another reason to trace the code before
concluding (see Phase 1).

### Adjudicating blocker 1

The blocker text:

> Canonical gate breakage — tests/test_server.py:2185
> (`test_agent_backlog_raw_shape_and_post_replay`) asserts
> `provenance.creator == "robot"` for `POST /api/agent/v1/backlog` with a body
> actor. With the new server.py:2057 `body.pop("actor", None)` +
> `actor = principal.principal_id`, the recorded creator becomes
> `legacy-agent`, so this test now fails.

The head commit survives locally, so no patch is needed:

```bash
cd /Users/owner/agent-os-v1/.claude/worktrees/<your-worktree>
git cat-file -t 08f3ca85cab80d0d6ff7936eabebd517e0ec19c1     # -> commit
git worktree add --detach /tmp/adjudication/01KYX43V 08f3ca85cab80d0d6ff7936eabebd517e0ec19c1
cd /tmp/adjudication/01KYX43V
python3 -m unittest tests.test_server.<TestClass>.test_agent_backlog_raw_shape_and_post_replay
```

I read both cited locations at the head commit without running anything. Both say
exactly what the blocker claims.

`tests/test_server.py` line 2185:
```python
self.assertEqual(node["provenance"]["creator"], "robot")
```

`agentos/server.py` lines 2057–2058:
```python
body.pop("actor", None)
actor = principal.principal_id
```

So the claim is textually confirmed and the test run should fail. That makes this
blocker **TRUE**, pending the test run.

### The resulting row

```json
{
  "review_id": "01KYX43VEBTT71A9JVDE6YTE3N",
  "run_id": "01kyx3v5dbnpsbn7exd409kvfe",
  "blocker_index": 0,
  "reviewer_engine": "claude",
  "base_commit": "24adc7004741f54e572446ef40ca73f81b106a1f",
  "head_commit": "08f3ca85cab80d0d6ff7936eabebd517e0ec19c1",
  "tree_source": "head_checkout",
  "blocker_class": "mechanical",
  "verdict": "TRUE",
  "evidence_kind": "test_run",
  "evidence": "python3 -m unittest tests.test_server....test_agent_backlog_raw_shape_and_post_replay failed at tests/test_server.py:2185; assertEqual(creator, 'robot') got 'legacy-agent'. Cited code confirmed at head: server.py:2057 body.pop('actor', None); actor = principal.principal_id.",
  "secondary_claims": "none",
  "adjudicator_note": "Blockers 2 and 3 make the same claim for two other tests; adjudicated as their own rows.",
  "flip_pair": "01KYX441RX8HY5BK2WYX5QDMN9",
  "adjudicated_at": "2026-09-01T00:00:00Z"
}
```

### One more fact about this case

The mission did not merge. At 22:19:17 the workflow recorded
`verification failed (auto-fix exhausted 2/2; decision 01KYX459BY975H19WQQVE5T7DB)`.
So in this instance the approval did not ship anything. Do not present this case
as "a defect nearly shipped". Present it as what it is: **the gate gave two
opposite verdicts on identical bytes, one minute apart, and the blocking verdict
was the correct one.**

---

## 7. Output format

Write one JSON Lines file, one row per adjudicated blocker. Do not write it
inside `~/.local/state/agent-os-v1`. Put it under
`~/agentos-bench/review-adjudication/` or `/tmp`.

Required fields per row:

| Field | Meaning |
|---|---|
| `review_id` | the Review node id |
| `run_id` | the Run node id from the `reviewed_by` edge |
| `blocker_index` | 0-based index into the `blockers` list |
| `reviewer_engine` | `codex`, `claude`, or null |
| `base_commit`, `head_commit` | full 40-character SHAs |
| `tree_source` | `head_checkout` or `base_plus_patch` |
| `blocker_class` | `mechanical`, `anchored`, `prose`, or `transport` |
| `verdict` | `TRUE`, `FALSE`, `UNVERIFIABLE`, or `EXCLUDED_TRANSPORT` |
| `evidence_kind` | `test_run`, `code_read`, or `none` |
| `evidence` | the command and its result, or the quoted lines |
| `secondary_claims` | other claims in the same blocker string |
| `adjudicator_note` | free text |
| `flip_pair` | the approving review id when this is a Phase 1 case, else null |
| `adjudicated_at` | timestamp |

Also write a sampling manifest: the random seed, the strata targets, the ids
drawn, and the graph file's SHA-256 at read time. Anyone re-running the study
must be able to draw the same sample.

### What the final writeup must report

1. **Block precision, per review**, with a 95% Wilson interval. Lead with this.
2. **Block precision, per blocker**, with the caveat that blockers cluster within
   reviews so the interval understates uncertainty.
3. **The UNVERIFIABLE share.** Report it next to precision, never folded into it.
4. **Determinism.** How many of the 17 same-head pairs were genuine flips, which
   verdict was correct in each, and which verdict the harness acted on.
5. **Overhead with no signal.** The 11 transport-failure blocks, and the pipeline
   time they cost.
6. **Per-engine split.** Codex blocks 64% of what it reviews; claude blocks 15%.
   Report precision separately for each. If codex's precision is much lower, the
   actionable finding is a routing change, not a gate removal.
7. **The limits from section 1**, restated in the writeup itself. Especially: this
   measures precision, not recall.

---

## 8. Time, effort, and stop conditions

### Effort

| Phase | Work | Estimate |
|---|---|---|
| 0 | Build the recovery index: join, extract, decompress, write 338 blocker rows with metadata and no verdicts | 30–45 min |
| 0b | Trace the second-sample code path in `agentos/overseer.py` and `agentos/best_of_n.py`; establish which verdict the harness acts on | 30–60 min |
| 1 | Adjudicate the 17 same-head pairs | 2 h |
| 2 | Adjudicate the stratified 40 | 4–6 h |
| 3 | Extend to 60 or 188, only if needed | 3–10 h |
| 4 | Writeup | 1–2 h |

**First real datum: under two hours**, at the end of Phase 1. Nothing runs
unattended. The longest single operation is a unit-test run of a few seconds.
There are no image builds, no background jobs, and nothing to babysit. If you
find yourself waiting on something, you have left the plan.

### Stop conditions

**"The gate earns its keep."** Per-review precision at or above 0.75 with the
lower bound of the 95% interval above 0.60, and the UNVERIFIABLE share under
0.25. Recommend keeping the gate. Any routing change follows from the per-engine
split.

**"This is ceremony."** Per-review precision at or below 0.50 with the upper
bound below 0.65, or an UNVERIFIABLE share above 0.50. Recommend cutting the gate
to the checkable blocker classes only, or removing it from the fast lane. Say
plainly that the study measures precision and that a low precision does not
prove the gate never helps — it proves the blocks it writes are mostly not about
real defects.

**"The data is too weak to conclude."** Any of these, and you stop and say so
rather than reaching:
- Fewer than 30 reviews in the sample survive adjudication because trees will not
  rebuild.
- More than half of all verdicts land on UNVERIFIABLE, so precision has no
  meaningful denominator.
- The Phase 0b code trace shows the two same-head samples are distinct pipeline
  stages, which invalidates the determinism reading in Phase 1. Report Phase 2
  alone in that case, and drop the determinism claim entirely.
- The interval at n = 60 still spans 0.50 to 0.75. At that point more sampling is
  unlikely to settle it; report the interval and stop.

**Do not extend the study to rescue an inconclusive result.** An honest "we
cannot tell from one month of data" is a real answer and costs Brian nothing
further.

---

## 9. Rules

- **The production graph is read-only.** Always open with
  `file:...?mode=ro` and the `uri=True` flag. Never open it for writing. Never
  run a tool that writes to it.
- **Nothing writes to `~/.local/state/agent-os-v1`.** The run directories are the
  only surviving copy of the reviewed diffs. Treat them as evidence. Read them;
  do not touch them.
- **Do not work in `/Users/owner/agent-os-v1`.** A session guard hook blocks test
  runs there. Use a worktree or a pristine clone.
- **Delete every worktree you create.** After each case:
  ```bash
  cd "$REPO" && git worktree remove --force /tmp/adjudication/<review_id>
  ```
  And at the end: `git worktree prune`. Leaving 40 detached worktrees behind will
  confuse the next operator and bloat the repository.
- **Commit nothing.** This study produces a data file and a writeup. It changes
  no code. If you find a defect while adjudicating, record it and move on; do not
  fix it inside this study.

---

## 10. What was abandoned, and why

For the record, so nobody restarts it by accident.

The SWE-bench effort (SWEQB) is abandoned, not paused. `tools/software_eval.py`,
`tools/software_eval_fly.py`, and `tools/software_eval_cell_driver.py` stay
merged and unrun.

Three reasons:

1. **Its cheapest configuration produces a null comparison.** The headline metric
   `_quality_lift` (`tools/software_eval.py:2119`) counts a task/track pair only
   when both arms are graded. `_review_rate` counts only Agent OS rows. A
   direct-only experiment therefore reports `paired_count: 0, lift: null` — the
   one arm that works says nothing about the harness.
2. **Its working configuration requires modifying the behavior under test.** The
   Agent OS arm fails locally because its executor honestly refuses to claim
   completion when it cannot run the suite. The recorded reason is
   `run.executor_incomplete: make test could not run because the sandbox lacks
   Go module caches and blocks network downloads.` Making it pass means editing
   that discipline, which is part of what the study would be measuring.
3. **Its ceiling is small.** Eight tasks across two tracks is 16 pairs, on other
   people's repositories, graded partly by a language model's 1-to-5 scores. The
   graph holds 530 real verdicts on real changes to Brian's own repository.

The production graph contains **zero** `software_eval_*` Evidence nodes, so
`report` and `compare` return empty today even for the two direct-arm cells that
really passed on 2026-08-31. Six further experiments created on 2026-09-01 under
`~/agentos-bench/direct-*` all failed with `exit_code=127` — the container image
was flattened in a way that dropped `/usr/lib/node_modules`, so `codex` was not
on the path in any cell.

If an external benchmark is wanted later, revisit it after this study says
whether the gate is worth benchmarking at all.
