# Post-graduation pushed-change ledger

Status: immutable review index prepared before rollback, 2026-08-15

## Boundary and preservation contract

- Last accepted Brain graduation checkpoint:
  `59730aece2b697f5b38dd325eec7c1b46db6c66b`
- First post-graduation commit:
  `66240556f2a11ff9dc1738c3ec7625ddd58504e7`
- Pre-revert tip:
  `f2da7ff75e84bed00eeb87920382e3cd46021946`
- Range: `59730aec..f2da7ff7`
- First-parent commits: 38
- Aggregate net delta: 150 files changed, 7,051 insertions, 3,745 deletions

The rollback uses ordinary Git reverts. It does not rewrite or delete these
commits. Reviewers can inspect the exact code with:

```sh
git log --first-parent --reverse 59730aec..f2da7ff7
git diff --stat 59730aec..f2da7ff7
git diff 59730aec..f2da7ff7 -- path/to/file
git show --stat --oneline <commit>
git show <commit> -- path/to/file
```

To test one candidate change without restoring the entire range, create a new
branch from the post-rollback main and cherry-pick the named commit. Some
commits depend on earlier commits in this ledger; reviewers must inspect parent
and file dependencies before cherry-picking.

## Complete commit ledger

| # | Commit | Date (Pacific) | Subject | Size |
|---:|---|---|---|---:|
| 1 | `66240556` | Aug 13 15:09 | docs: record always-on Brain execution plan | 1 file, +131/-0 |
| 2 | `5a479ba8` | Aug 13 16:22 | feat: make Brain event-driven and receipt-safe | 35 files, +3,318/-276 |
| 3 | `21d4f701` | Aug 13 16:31 | fix: register receipt gate and refresh iOS proof | 5 files, +57/-22 |
| 4 | `49a9bf02` | Aug 13 16:40 | test: make Brain release proofs deterministic | 2 files, +46/-12 |
| 5 | `a297ff9b` | Aug 13 16:48 | test: synchronize Brain retry cadence proof | 1 file, +10/-2 |
| 6 | `9592eea5` | Aug 13 17:06 | fix: make Brain provider pins strict | 5 files, +42/-30 |
| 7 | `9058998a` | Aug 13 17:15 | test: bind native Brain proof to provider pins | 1 file, +5/-5 |
| 8 | `c49cdb0d` | Aug 13 17:40 | brain: plan managed ideas from immutable snapshots | 5 files, +130/-27 |
| 9 | `6bab8f2b` | Aug 13 17:52 | test: refresh native Brain proof for snapshot planning | 1 file, +5/-5 |
| 10 | `2a609844` | Aug 13 19:18 | fix: keep Work lineage within product nodes | 2 files, +61/-2 |
| 11 | `4df0a0e2` | Aug 13 19:25 | test: advance native proof binding for Work projection | 1 file, +1/-1 |
| 12 | `e8164e73` | Aug 13 19:39 | fix: collapse superseding builds into one Work row | 2 files, +55/-1 |
| 13 | `72088a92` | Aug 13 19:44 | test: bind native proof to Work deduplication | 1 file, +1/-1 |
| 14 | `a0231071` | Aug 13 20:46 | agentos: provide a fail-closed auxiliary-worktree helper | 3 files, +662/-0 |
| 15 | `d8bb8fcb` | Aug 14 09:46 | agentos: make overseer retry execution durable | 8 files, +640/-231 |
| 16 | `4d843ca5` | Aug 14 09:52 | test: cover retry lineage launch seam | 3 files, +7/-4 |
| 17 | `11f8b517` | Aug 14 11:59 | remove arbitrary mission size ceilings | 77 files, +357/-2,727 |
| 18 | `ebfb79a4` | Aug 14 12:36 | remove residual mission sizing contracts | 31 files, +87/-367 |
| 19 | `f33f3e7f` | Aug 14 12:54 | keep core approvals owner-only without Brain denials | 3 files, +53/-5 |
| 20 | `051a960a` | Aug 14 13:03 | refresh Brain simulator proof for owner-wait repair | 5 files, +9/-9 |
| 21 | `a04fbc6c` | Aug 14 13:22 | keep enforcement Build launch outside Brain authority | 2 files, +32/-14 |
| 22 | `8db4aa1e` | Aug 14 13:33 | bind native proof to enforcement handoff repair | 5 files, +9/-9 |
| 23 | `d3235134` | Aug 14 14:25 | fix canary counting for real mission approvals | 2 files, +21/-1 |
| 24 | `5d523604` | Aug 14 14:46 | stop Brain retries on product gate rejection | 2 files, +28/-11 |
| 25 | `e393f505` | Aug 14 14:54 | refresh native Brain proof for rejection handling | 5 files, +9/-9 |
| 26 | `f8591aab` | Aug 14 15:53 | route Anthropic models through Claude CLI | 11 files, +112/-40 |
| 27 | `51b98f14` | Aug 14 16:36 | fix Brain Idea lifecycle sensing | 2 files, +67/-8 |
| 28 | `de573cfe` | Aug 14 16:45 | refresh Brain native proof binding | 2 files, +6/-6 |
| 29 | `16f66b63` | Aug 14 17:35 | bind retry prompts to rejected reviews | 3 files, +145/-18 |
| 30 | `ccc3de05` | Aug 14 17:41 | complete launch seam graph fixtures | 2 files, +3/-0 |
| 31 | `8c8fa7ad` | Aug 14 18:51 | define deterministic notification episode identity (#638) | 2 files, +504/-0 |
| 32 | `ba7f47a9` | Aug 14 19:00 | record notification episode clone baseline | 1 file, +2/-1 |
| 33 | `cd42c684` | Aug 14 19:24 | project notification episode identity (#639) | 3 files, +445/-5 |
| 34 | `67475a07` | Aug 14 19:31 | preserve notification episode compatibility | 4 files, +18/-12 |
| 35 | `5b7cf60e` | Aug 14 19:51 | retain interview-planned missions in Brain scope | 2 files, +99/-10 |
| 36 | `c3b87d24` | Aug 14 20:04 | refresh Brain simulator proof binding | 1 file, +5/-5 |
| 37 | `2ed05bdf` | Aug 14 20:16 | preserve canonical notification provider identity (#640) | 1 file, +245/-68 |
| 38 | `f2da7ff7` | Aug 14 20:21 | revert the #640 notification-provider change | 1 file, +68/-245 |

## Code inventory by workstream

### Always-on runtime and durable Decision receipts

Commits: `66240556`, `5a479ba8`, `21d4f701`, `49a9bf02`, `a297ff9b`

Principal code:

- new `agentos/brain_runtime.py` event-led driver;
- new `agentos/decision_receipt.py` receipt projection and answer wrapper;
- graph event cursor support and planning-job completion/failure events;
- Brain/server/doctor integration;
- browser Decision receipt persistence and rendering;
- native iOS receipt models, persistence, routing, and UI;
- runtime, receipt, web, and native contract tests; and
- release-gate and proof-artifact changes.

### Provider pins and immutable planning snapshots

Commits: `9592eea5`, `9058998a`, `c49cdb0d`, `6bab8f2b`

Principal code:

- explicit execution/review provider binding;
- strict reviewer selection;
- managed-Idea planning from immutable source snapshots; and
- Brain, mixer, backlog, and proof tests.

### Work projection lineage and duplicate collapse

Commits: `2a609844`, `4df0a0e2`, `e8164e73`, `72088a92`

Principal code:

- Work lineage restricted to product nodes;
- collapse of superseding Build rows into one Work row; and
- Work API and native-proof updates.

### Auxiliary worktree tooling

Commit: `a0231071`

Principal code:

- new `tools/aux_worktree.py`;
- state-permission tests; and
- Agent OS babysitting instructions.

This commit was authored as `Agent OS <agentos@local>` but is included because
the primary agent launched and supervised it during the post-graduation range.

### Overseer rejection and retry recovery

Commits: `d8bb8fcb`, `4d843ca5`, `16f66b63`, `ccc3de05`

Principal code:

- new `agentos/recovery.py` retry lineage and rejected-review context;
- service/policy/API/operations integration;
- recovery, retry, engine-mixer, and service-loop tests; and
- structural baseline changes.

### Mission sizing and envelope removal

Commits: `11f8b517`, `ebfb79a4`

Principal code:

- removal of size gates, file/line envelopes, and residual sizing contracts;
- changes across planning, oversight, policy, recovery, routing, transitions,
  projections, web, iOS contracts, documentation, skills, and proof assets;
- deletion or contraction of corresponding tests and fixtures; and
- baseline updates.

This is the broadest and most destructive part of the range: 77 files in the
first commit and 31 in the follow-up.

### Brain authority, canary, lifecycle, and provider routing repairs

Commits: `f33f3e7f`, `051a960a`, `a04fbc6c`, `8db4aa1e`, `d3235134`,
`5d523604`, `e393f505`, `f8591aab`, `51b98f14`, `de573cfe`, `5b7cf60e`,
`c3b87d24`

Principal code:

- owner-only core approvals;
- enforcement Build launch kept outside Brain authority;
- canary approval accounting;
- stop-on-product-gate-rejection behavior;
- Anthropic routing through Claude CLI rather than OpenCode;
- Idea lifecycle and interview-planning scope changes; and
- repeated iOS simulator proof refreshes.

### Notification episode identity

Commits: `8c8fa7ad`, `ba7f47a9`, `cd42c684`, `67475a07`, `2ed05bdf`,
`f2da7ff7`

Principal code:

- new `agentos/notification_episode.py`;
- canonical episode identity projected through attention and APNs;
- extensive attention/APNs tests;
- structural baseline updates; and
- a provider-identity change that was immediately reverted after review.

## Exact aggregate file inventory

Run the following command for the authoritative 150-path inventory, including
binary proof artifacts:

```sh
git diff --name-status 59730aec..f2da7ff7
```

For line-level additions and deletions:

```sh
git diff --numstat 59730aec..f2da7ff7
```

For a machine-readable commit-to-file ledger:

```sh
for commit in $(git rev-list --first-parent --reverse 59730aec..f2da7ff7); do
  git show -s --format='%H|%aI|%an|%s' "$commit"
  git diff-tree --no-commit-id --name-status -r "$commit"
done
```

## Pull-request-linked commits in the range

- `8c8fa7ad` — PR #638
- `cd42c684` — PR #639
- `2ed05bdf` — PR #640
- `f2da7ff7` — direct revert of PR #640's change

Other commits in the range were direct or squash-style main commits whose
subjects do not identify a pull request. Their full identities remain recorded
above and in Git.

