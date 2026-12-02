# Changed-file manifest

Agent OS creates one changed-file manifest after the executor's candidate is
committed and before it runs any verification command. Failure to resolve the
commits or to obtain a complete, unambiguous Git observation fails the pipeline;
verification, independent review, approval, and delivery are not attempted.

## Canonical form and binding

Version 2 is a UTF-8 JSON object with `format` set to
`agentos-changed-file-manifest`, `version` set to `2`, full `base_commit` and
`head_commit` object names, a `policy` object, and an `entries` array. JSON keys
are sorted, no insignificant whitespace or ASCII escaping is emitted, and
entries sort by effective path, old path, then change kind. `manifest_digest`
is lowercase hex SHA-256 of those exact canonical UTF-8 bytes. Thus the digest
binds both full commits even when their changed paths happen to be identical,
and it binds the artifact policy and every content descriptor below.

Each entry records `status`, semantic `change_kind`, old/new repository-relative
POSIX paths (null when absent), six-digit old/new modes, full old/new Git object
names, and rename/copy `similarity` when Git supplies it. It also records the
boolean classifications `binary`, `generated`, `submodule`, `mode_changed`, and
`large_generated`, plus the `before`, `after`, and `review` objects below.

## Content identity

Every entry carries an explicit `before` and `after` descriptor — one per side,
always present, never inferred from the other. A descriptor holds:

| field | meaning |
| --- | --- |
| `present` | false exactly when that side's mode is `000000` |
| `path` | that side's repository-relative path, or null when absent |
| `mode` | that side's six-digit Git mode |
| `object_id` | that side's full Git object name |
| `object_type` | `blob`, `commit` (gitlink), or `absent` |
| `content_sha256` | lowercase hex SHA-256 of the exact committed bytes |
| `size_bytes` | exact committed byte size |
| `content_hashed` | whether bytes were actually read and hashed |

Content comes from the bound base and candidate trees through `git cat-file`,
never from mutable worktree files, so uncommitted edits and untracked files
cannot change what the manifest says. Blobs are streamed through SHA-256 in
64 KiB chunks and their length is checked against Git's declared object size, so
a large artifact is identified without ever being held in memory, copied into a
prompt, or embedded in an evidence payload. One deadline covers the whole read,
and each read waits on the pipe with the remaining budget rather than blocking
in `read()`; a `cat-file` that stalls without reaching EOF is killed at the
deadline and raises `manifest.git_failed:cat-file`.

A symlink is an ordinary blob whose bytes are its target path, and it is hashed
as exactly those bytes. A gitlink is reported honestly: `object_type` is
`commit`, `object_id` is the exact referenced commit, `content_hashed` is false,
and `content_sha256`/`size_bytes` are null — Agent OS does not have the
submodule's objects and never claims to have hashed them. An absent side (the
before side of an add, the after side of a delete) is stated explicitly rather
than omitted.

## Git semantics

The manifest uses NUL-delimited `git diff-tree --raw` with full object names,
recursive traversal, rename detection, and copy detection including unmodified
copy sources. A second NUL-delimited `git diff --numstat` observation must agree
exactly with the raw entry identities. Its `-`/`-` marker is the sole binary
classification; Agent OS does not inspect or guess from file contents or names.

Supported Git statuses are `A` (added), `M` (modified), `D` (deleted), `R`
(renamed), `C` (copied), and `T` (type changed). A mode change is true only when
both paths exist and their modes differ. A submodule is an entry whose old or
new mode is Git's `160000` gitlink mode. Adds and deletes retain Git's zero mode
and zero object identity on the absent side.

Repositories declare generated files with the boolean Git attribute
`agentos-generated`, for example:

```gitattributes
dist/** agentos-generated
```

The attribute is queried from the candidate head tree for present paths and
from the base tree for deleted paths. The boolean `set` state and assigned
values (for example, `agentos-generated=true`) mean generated; `unset` and
`unspecified` mean not generated. Assigned values are preserved only as Git's
declaration state and do not add value-specific classification semantics.
Whichever of the two still contains the artifact is its *applicable tree*.

Only the committed tree may declare attributes. The system and global attribute
files are disabled for every observation, and because Git offers no switch for
the repository's own `$GIT_DIR/info/attributes`, a non-empty one fails the
observation closed with `manifest.attribute_source_untrusted` rather than let an
untracked local file invent coverage the tree never declared.

Every observation also runs with `GIT_NO_REPLACE_OBJECTS=1`. A `refs/replace`
mapping substitutes different bytes for an existing object name, so without it
the manifest could attest a size and content hash the committed history never
contained while `diff-tree --raw` still reported the original object name. The
setting covers every Git read the generator makes — `diff-tree`, `--numstat`,
`check-attr`, the `cat-file` batch inspection, and the streaming blob hash —
and the reviewer's text diff. Installing a replacement therefore changes
neither the canonical manifest nor its digest, a freshness re-observation made
while one exists stays valid, and a reviewer reads the committed change.

## Review representation and coverage

Every entry states how it can honestly be shown to a reviewer, in `review`:

- `representation` — `text-diff`, `metadata-v1`, or null when uncovered.
- `requires_metadata` — whether a text diff is insufficient for this entry.
- `reason` — `ordinary_text`, `binary`, or `large_generated`.
- `declaration` — `metadata-v1` when the repository declared it, else null.
- `policy` — `covered_text_diff`, `covered_metadata_v1`, or `uncovered`.
- `metadata` — the bounded metadata-v1 representation, or null.

Ordinary textual entries get the `text-diff` representation: the reviewer reads
them in the diff. Two kinds of entry cannot be read that way and require an
explicit declaration instead:

- **Binary** entries, at any size, as classified solely by numstat.
- **Generated** entries whose committed content on either side exceeds the
  **large-generated threshold of 1 MiB (1048576 bytes)**. A generated text
  artifact at or below the threshold is still reviewable as a diff and is
  covered by `text-diff`. Machine output past that size is not something a
  reviewer reads, so it must be declared.

Coverage is declared in the applicable committed tree with the Git attribute
`agentos-review` set to exactly `metadata-v1`:

```gitattributes
assets/** agentos-review=metadata-v1
dist/**   agentos-generated agentos-review=metadata-v1
```

`unset` and `unspecified` mean no declaration. Any other value — including the
bare boolean form, which Git reports as `set` — is rejected as
`manifest.unsupported_review_declaration`. `metadata-v1` is the only approved
non-text representation; Agent OS runs no textconv filters, renderers, plugins,
MIME sniffers, or binary-analysis tools.

The metadata-v1 representation contains only the entry's change kind, its old
and new paths, its two content descriptors, and its classification booleans —
never one byte of the artifact itself. That guarantee is enforced on the
reviewer prompt too: the text diff handed to the independent reviewer excludes
every path belonging to a `metadata-v1` entry, so a declared artifact cannot
spend the diff budget on its own content, and the diff is taken with
`--no-textconv` and `--no-ext-diff` so a repository-configured textconv or
external diff command cannot render those bytes into the prompt either.

A declaration on an entry that does not require one is harmless surplus:
repositories declare whole directories, and the small text files inside them
stay reviewable as diffs and keep the `text-diff` representation.

## Rejection rules

`enforce_artifact_policy` refuses any candidate containing an entry whose
policy is `uncovered`, with `manifest.uncovered_binary:<paths>` or
`manifest.uncovered_large_generated:<paths>`. The service calls it in the same
step that generates the manifest — before the first verification command runs
and long before any reviewer is invoked, so an uncovered artifact is never
silently downgraded to reviewed. The overseer repeats the check on the manifest
it is handed and refuses to open a reviewer transport if one slipped through.

The generator rejects Git command errors and timeouts, missing/non-commit
revisions, malformed or non-NUL-terminated records, unsupported statuses,
non-UTF-8 paths, empty/absolute/backslash paths, `.` or `..` components,
duplicate or contradictory entries, incomplete attribute results, and any
disagreement between raw and binary observations. It never returns an empty or
partial fallback after an observation failure. A valid empty manifest is only
possible when two different bound commits have no tree changes. Version 2 adds
entries whose paths, similarity, or modes disagree with their claimed status,
untrusted attribute sources, unsupported review declarations, and missing or
short object content.

Raw-record uniqueness uses the same normalized `(old_path, new_path)` identity
as later numstat reconciliation: the missing side of an add or delete is filled
with its present path before uniqueness is accepted. Consequently every changed
path produces exactly one normalized manifest entry, and duplicate observations
or contradictory delete/add records for the same path are rejected as
`manifest.duplicate_or_contradictory`. Rename and copy records retain their
distinct old-to-new path identity, while duplicate destinations remain invalid.

`validate_manifest` checks a service-provided manifest without observing Git
again, and rejects semantic corruption even when the digest was recomputed to
match. Its stable error codes are:

| code | cause |
| --- | --- |
| `manifest.digest_mismatch` | digest does not match the canonical bytes |
| `manifest.binding_mismatch` | format, version, base, or head disagrees |
| `manifest.policy_mismatch` | policy block is not this build's policy |
| `manifest.malformed_entries` | entries is not a list |
| `manifest.malformed_entry` | unknown/missing keys, bad mode, oid, or flag |
| `manifest.unsupported_status` | status unknown or inconsistent with kind |
| `manifest.content_descriptor_invalid` | hash or size is not well formed |
| `manifest.content_descriptor_mismatch` | descriptor contradicts the entry |
| `manifest.classification_mismatch` | a flag does not follow from the facts |
| `manifest.review_representation_invalid` | representation not derivable |
| `manifest.coverage_declaration_invalid` | declaration or policy not derivable |
| `manifest.entry_order_invalid` | entries are not in canonical order |

## Freshness: invalidation before review and before delivery

A recorded manifest describes the candidate as it was. Agent OS regenerates the
complete manifest and compares it byte-for-byte at two later points, via
`compare_observation`, which raises `manifest.candidate_changed` on any
difference in digest, hash, size, mode, classification, policy, or coverage:

1. **Final review admission**, immediately before the gate. A difference means
   the verification that passed was about a different candidate, so the mission
   moves to `RECOVERY_REQUIRED` and **no reviewer is invoked at all**.
2. **Immediately before delivery**, in `_deliver` — the single entry point for
   automatic, human-gated, and retried delivery alike. The fresh observation is
   compared against the manifest the *approved review* actually read. A
   difference, a missing approved review, or a review bound to a different head
   refuses delivery and requires a new verification and review cycle.

The second check is what a head-equality check cannot do. Identical base and
head commits normally imply identical content, so this catches the cases where
that implication breaks: object-store tampering, and changed `.gitattributes`
sources altering classification or coverage. `git replace` refs are handled by
prevention rather than detection — because every observation disables them,
they never alter an observed identity, so installing one neither changes the
digest nor invalidates an honest candidate.

## Fail-closed Git inspection

Manifest generation is one of several Git observations that decide whether a
candidate reaches verification, an independent reviewer, or delivery. All of
them share one contract, defined in `agentos/git_inspection.py`: an inspection
that did not demonstrably succeed is never allowed to look like an observation.
A failed `git diff` is not an empty diff, a failed `git status` is not a clean
worktree, and a truncated numstat is not a small change.

Every read-only candidate observation must clear three checks before its output is
used. Worktree allocation, cleanup, branch/ref maintenance, staging, and commit
commands retain their existing execution behavior and are outside this policy:

1. **Successful exit status** — only explicitly allowed return codes pass.
   `git show-ref --verify` is the rare case that treats `1` as data ("the ref is
   absent"), and it says so explicitly.
2. **Acceptable stderr** — a read-only observation that writes to stderr is
   rejected as degraded, because Git warns there precisely when it could not see
   everything it was asked about.
3. **Strict complete-output parsing** — records are NUL-delimited and parsed
   whole. A malformed record fails the observation rather than being skipped,
   and an unreadable candidate file fails rather than being ignored. Both used
   to silently understate a candidate's real size.

Elapsed time is not a fourth verdict. The mission watchdog reports a
long-running Git observation without killing it, changing mission state, or
retrying it; only Git's actual exit and the evidence it returns decide the
inspection.

Diff commands disable external diff drivers with the `--no-ext-diff` flag rather
than an empty `-c diff.external=` override; the empty override makes Git try to
execute the empty string and die, turning a readable candidate into a spurious
failure.

### Failure contract

Failures raise `GitInspectionError`, carrying a stable `code`, the `operation`
and pipeline `stage` that failed, bounded diagnostic `detail`, and a non-empty
`remediation` hint. `ManifestError` and the read-side
`WorktreeInspectionError` are subclasses, so a single handler covers every
inspection in the candidate path while manifest and mutation-side
`WorktreeError` behavior keep their existing meaning.

| Code | Meaning |
| --- | --- |
| `git.launch_failed` | Git could not be started |
| `git.timeout` | Legacy/external wrapper reported deadline expiry; core inspection no longer emits this |
| `git.command_failed` | Git exited non-zero |
| `git.stderr_not_empty` | Git warned while reporting success |
| `git.executable_missing` | The pinned Git binary is absent |
| `git.invalid_revision` | The revision is not a usable commit name |
| `git.invalid_object_id` | Output was not a full hexadecimal object ID |
| `git.missing_object` | A required object is absent or corrupt |
| `git.malformed_output` | Output did not match its documented record format |
| `git.output_not_utf8` | Non-UTF-8 output where text was required |
| `git.incomplete_observation` | Fewer records than the candidate requires |
| `git.unreadable_candidate_file` | A candidate file could not be read or counted |

Remediation is semantic, not decorative: each hint names the concrete next
action — repair and *retry the pipeline for this run* when the candidate is
intact, or *start a new run* when the candidate itself can no longer be trusted.
Every code resolves to a non-empty hint, including codes with no specific entry.

### Pipeline behavior

When any candidate inspection fails, the service appends a `git.inspection_failed`
Event linked to the run carrying the code, operation, stage, detail, and
remediation, and exposes the code and hint in the mission's blocking reason.
These are payload facts on the existing append-only Event type — no graph
taxonomy is added. Failures that sit in the poll loop are recorded once per
(stage, code) rather than once per poll.

The affected run then stops or moves to recovery, and no independent reviewer,
executor fix run, or delivery effect is invoked from the incomplete observation:

- **Head resolution, cleanliness, candidate stats, manifest generation** — the
  mission stops; verification and review are never attempted.
- **Final reviewer diff** — the overseer returns a non-approving verdict with no
  reviewer engine and no drift reasons *before* MissionService resolves any
  reviewer transport or the overseer invokes one.
  Because it carries no drift reasons, the service routes it as infrastructure
  rather than an executor mistake, so no fix budget is spent on it.
- **Mid-run checkpoint** — the checkpoint is advisory and by design never cancels
  a run, so the failure is recorded and the poll is skipped. No checkpoint
  reviewer sees a partial worktree.
- **Delivery retry and amendment answers** — admission is refused, because a
  candidate whose head and cleanliness cannot be observed cannot be confirmed as
  the reviewed one.

A reviewer is therefore invoked only after the complete candidate inspection set
succeeds, still bound to the approved base and the exact candidate head from
AOSV1-037. Diff truncation is a presentation cap applied to a diff that was
already fully observed; it can never stand in for an observation that failed.

Crucially, a genuinely successful empty diff stays distinguishable from a failed
one: only a successful observation can return the empty string, and its manifest
still binds two distinct commits.

## Pipeline and evidence

The service retains the generated manifest object and digest and supplies that
same immutable value to every verification command and the final overseer. Each
verification observation and its Evidence node records the base, exact candidate
head, digest, and canonical manifest. Before transport, the overseer recomputes
the digest and checks format/version/base/head binding without invoking Git; the
complete manifest is included in the review request. The Review node records the
same binding and manifest. JSON evidence packs expose it at
`runs[].changed_file_manifest` and retain the full Evidence and Review payloads;
Markdown packs render the binding, summary, and every entry. These are payload
facts on existing Evidence and Review nodes—no graph taxonomy is added.

Version 2 extends each of those steps with the artifact facts above. The
overseer also checks the policy block, every entry's descriptors, and its
coverage, and refuses uncovered artifacts; the review request carries a bounded
per-artifact coverage listing naming each side's hash, size, mode, and object
type. Both exports carry `policy` and the full per-entry descriptors,
classifications, and coverage decisions, with Markdown rendering per-side
identity (SHA-256, size, and mode for hashed sides; object type and name for
gitlinks; `absent` for absent sides). Neither export embeds artifact bytes.
