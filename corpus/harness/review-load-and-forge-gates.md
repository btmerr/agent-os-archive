---
title: Review load and forge-native gates — the merge queue is the constraint
source: Faros, LinearB, GitHub changelogs, arXiv; reconciled 2026-09-11, Anthropic Code Review docs read 2026-11-02, SDLC post read 2026-10-26
fetched: 2026-11-02
reverify: 60
topics: code review, merge conflicts, GitHub, Copilot, telemetry, positioning
kind: research
corpus_status: current
applies: planning, review
paths: docs/POSITIONING.md, agentos/delivery.py, agentos/merge_grant.py
---

# Review load and forge-native gates

Use this when reasoning about admission, landing, review, or positioning.

## Telemetry

Faros AI Engineering Report (2026-04-12; 22,000 developers, 4,000+ teams,
within-organization low versus high AI adoption): incidents-to-PR ratio
+242.7%, bugs per developer +54%, median time in review +441.5%, PRs merged
with no review +31.3%, code churn +861%, epics per developer +66%. Vendor
report. Source: https://www.faros.ai/blog/ai-acceleration-whiplash-takeaways

LinearB (8.1M PRs, blog 2026-05-04; Grok discovery): agentic PRs merge
within 30 days 32.7% versus 84.4% unassisted; P75 pickup 17.6 hours versus
3.4.

Anthropic on its own development (claude.com blog, 2026-07-21, read
2026-10-26; reachable for the first time, so dated outside the refresh
window). Vendor claim about itself: Claude "authors about 80% of the code
merged into our codebase today"; engineers "ship 8x as much code per quarter
as they did from 2021 to 2025"; the share of PRs receiving substantive review
comments "has grown from 16 to 54%"; and it estimates "a third of the bugs
behind past claude.ai incidents would have been caught" by its current
automated processes. Customer figures in the same post: Intercom
"auto-approves 19% of its PRs" with "downtime from breaking code changes
dropped 35%", and CircleCI "doubled the rate at which agent tasks convert
into completed pull requests".

The same post sets out the control model: "agents aren't merging code to
production unchecked", code is tiered by risk, "entire codebases have strict
human approval processes", "a risk-weighted sample is reviewed by humans",
and human engineers keep "directing, setting intent, and owning final
approval". Containment is drawn "around access and actions, not around a
model's instructions", with agent traffic on remote VMs egress-allowlisted.
https://claude.com/blog/how-anthropic-secures-its-ai-native-software-development-lifecycle

Read against the Faros rows: this is the first vendor account where review
load rose with AI authorship rather than collapsing, and it is paid for with
risk tiering and a human approval gate, not with a better reviewer.

## Concurrent agent PRs conflict

arXiv:2607.04697 (2026-07-06; 33,596 agent PRs, 2,807 repositories):
cross-agent concurrent PR pairs conflicted 41.7% versus 19.8% same-agent.
40.2% of repositories had concurrent agent PR pairs; 53.4% within one week.
Most conflicts were in source files, not manifests.

Correction path: record conflict outcomes by declared-path overlap at
landing before building any scheduler.

## Description and diff disagree

Mined study of 23,247 agentic PRs (Grok discovery, not fetched): 1.7% had
high message-code inconsistency; 45% of those claimed unimplemented changes;
acceptance 28.3% versus 80.0%. The Agent OS answer is the overseer rule that
an unconfirmed success criterion blocks delivery.

## The forge is becoming the control plane

GitHub, in order:

- 2026-06-09: security validation for third-party coding agents including
  Claude and Codex (CodeQL, advisory database, secret scanning; on by
  default; no Advanced Security license).
  https://github.blog/changelog/2026-06-09-security-validation-for-third-party-coding-agents/
- 2026-06-17 and 2026-08-27: caps on open PRs from users without write
  access, then org-wide.
- 2026-09-01: Copilot approvals can count toward required-approvals rules;
  off by default; path-restrictable; dismissed on new commits.
  https://github.blog/changelog/2026-09-01-copilot-code-review-can-now-approve-pull-requests/

Cross-product AI-to-AI review is about 1.6% of AI-authored PRs but grew two
orders of magnitude in 2025 (arXiv:2608.21311, 2026-08-21).

## A wider diff costs acceptance

One number from outside the forge sources sharpens the admission case. On
FrontierCode, which "evaluates whether a code change could be merged without
human edits" and "penalizes out-of-scope changes, even if they are
high-quality or helpful," Claude Sonnet 5.5 scored lower at Max effort than
at Xhigh because at Max it more often ran a review skill across many
subagents, producing a timeout or out-of-scope edits in two examined cases
(Anthropic launch page, 2026-09-28, read 2026-10-05). Vendor claim,
self-reported.

Reading: scope discipline is not only a review preference, it is measurable
in merge readiness. The Agent OS rule that a change carries no unrelated
cleanup has a benchmark-shaped argument behind it now.

## One vendor's reviewer refuses to gate

Anthropic's Code Review for pull requests declines the gate on purpose
(docs read 2026-10-12). Findings "don't approve or block your PR". The check
run "always completes with a neutral conclusion so it never blocks merging
through branch protection rules", including when a review fails or times
out. To gate on it you read the severity breakdown from the check run
yourself: the last line of the Details text is machine-readable, for example
`{"normal": 2, "nit": 1, "pre_existing": 0}`.

It reads `CLAUDE.md` at every directory level as project context and files
newly introduced violations as nit-level findings; `REVIEW.md` "reaches
every finding and verification agent directly", so repo-specific checks land
more reliably there than in a long `CLAUDE.md`. Two engine fixes in October
changed which copy of the rules a review obeys: reviews now read a
`CLAUDE.md` the pull request edits from the base branch (2.1.292,
2026-10-06), and no longer skip a large one in that case (2.1.296,
2026-10-09).

The authority file is now documented as unreachable from the change under
review: `REVIEW.md` is read "from the base or default branch and never from
the pull request's own changes" (docs read 2026-10-26). That is the property
Agent OS asserts for a spec, published by a vendor for a reviewer.

The gating recipe is documented too, and it fails closed (same page, plus
the pull-request page read 2026-10-26). The check run's Details text ends in
an HTML comment whose payload is a severity count object, for example
`{"nit":1,"normal":2,"pre_existing":0}` inside
`<!-- bughunter-severity: ... -->`, and an operator script takes the counts
"from the last line only". `normal` holds the Important findings. Three
cases the page spells out: a title starting `Code review not repeated`
means an earlier result was kept while its Important findings are still
open, and the check
run has no severity line; a title ending `no new changes` can pass without
reading counts; and when the line is missing, "treat that as no verdict
rather than as zero findings" -- a failed, timed-out, canceled, or superseded
review has none, and "some completed reviews have none either". Counts
otherwise include still-open findings from earlier reviews of the same pull
request. The check run concludes neutral, or skipped when a push kept the
earlier result, and "never concludes as a failure".

Three facts about when a review exists at all, read 2026-11-02 from the
changelog. A review could be bound to the wrong commit: until 2.1.312
(2026-10-27) Code Review reviewed "an outdated commit, or none at all, when
GitHub delivered a push event late", and it "now reviews the pull request's
current commit". A review whose session fails to start on a transient server
fault is retried once automatically and its check run says so (2.1.311,
2026-10-26). And when the model still cannot analyze a change on the
automatic retry, the check run now says no further automatic review will
start (2.1.311). Read with the no-verdict rule above: the gate has to treat
"no review" and "a clean review" as different, and the engine is adding the
words that tell them apart. A findings-by-severity card with a daily chart
and per-severity counts was added to the Code Review analytics page (2.1.316,
2026-10-31), so the vendor now reports severity mix over time rather than
only per pull request.

Three more review-plane facts from the same window. The review level is
Quick, Standard, or Deep, chosen once for the organization with a per-repo
override, Standard by default, and a deeper level costs more; Code Review
"chooses the Claude models that reviews run on", with no admin model choice.
Access inside a review is read-only, it pushes no commits, and it resolves
only its own threads. And two engine changes tightened the loop:
`@claude review stop` ends an `@claude review always` subscription
(2.1.307, 2026-10-21), and re-reviews "no longer open with LGTM while
earlier blocking findings are still open" (2.1.305, 2026-10-20).
https://code.claude.com/docs/en/code-review ,
https://code.claude.com/docs/en/code-review-pull-requests

## Agent OS reading

Independent review and one binding authority remain the differentiator, and
the gating question now has two answers to point at: one vendor hands
gating to the operator's own CI, verified on its page, and GitHub's reviewer
is reported to count toward required approvals where an administrator allows
it, which is still unverified. The product story
must say why a recorded, exact-commit review inside Agent OS beats either:
exact authority, sealed proof, and an account of what was accepted and why.

Two of those claims now have a vendor-published equivalent to position
against rather than a gap to claim: review instructions that the change
cannot edit, and a gate that reads a missing verdict as no verdict. What is
still only Agent OS's: the verdict binds to an exact commit, the proof is
executed rather than read, and the record says what was accepted and why.

## Invalidation

Re-verify if Faros or LinearB publish a 2027 report, or if GitHub makes
Copilot approvals count by default.

The telemetry and GitHub rows were not re-verified on 2026-09-28,
2026-10-12, 2026-10-26, or 2026-11-02: github.blog, faros.ai, linearb.io, and
docs.github.com are unreachable from the refresh container all four weeks, on
the HTTPS proxy and on the fetch tool alike.
The 2026-09-01 Copilot-approval claim stays in doubt and is the first thing
to check when a fetch is possible; search
summaries describe it as a public preview that an administrator must allow,
which fits the entry but was not read on the page. Unverified search
summaries also place two further Copilot review changes in this window, a
Balanced default on 2026-09-28 and REST and GraphQL access with a per-request
effort level on 2026-10-02, plus the 2026-09-18 and 2026-09-23 entries that
remain unread.
