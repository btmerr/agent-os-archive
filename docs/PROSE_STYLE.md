# Prose style authority — owner-facing text

Status: adopted 2026-08-24 (owner request: adapt the ranked anti-slop
skills as Agent OS capabilities).
Sources: hardikpandya/stop-slop and petergyang/no-ai-slop (the top two of
the ranked list), distilled and merged with Brian's standing write-plainly
rules (Simplified Technical English, Zinsser's four principles).
Mechanical half: `agentos/prose_slop.py` (advisory findings only; the
banned lists there are the machine-readable subset of this document).
Consumers: the Oracle planning preamble (delivery titles, decision
questions, success criteria, why_now) and spec_gate's advisory prose
check. The Brain doctrine (corpus/brain-doctrine.md) is guarded
agent-instruction authority; folding these rules into it takes the full
review lane and is queued separately.

## The rules

1. Lead with the point. No throat-clearing openers ("Here's what...",
   "Let's dive in"), no meta-narration ("In this report...").
2. Short sentences, active voice, a human or named component as the
   subject. Never let inanimate things do human verbs ("the decision
   emerged").
3. Be concrete. Names, numbers, commands, file paths, and consequences
   beat abstractions. "Cut review time from 30 minutes to 8" beats
   "significantly improved efficiency."
4. The portability test: a sentence that could move unchanged to any
   other project is filler. Cut it or make it specific to this one.
5. No banned marketing words (delve, leverage, seamless, robust-as-praise,
   transformative, game-changer — full list in `agentos/prose_slop.py`).
6. No "not just X, it's Y" contrasts. State Y.
7. No em-dash chains. One idea per sentence.
8. No vague magnitude claims ("dramatically improves"). Give the number
   or drop the adverb.
9. Trust the reader: no "it's worth noting", no hand-holding, no
   commentary labeling a point important instead of showing why.
10. Keep real uncertainty. "I think" and "unverified" stay when they are
    true — honesty is never slop.

## What this governs

Owner-facing generated prose: mission goals, outcomes, why_now, success
criteria, delivery titles, decision questions and consequences, Brain
reports and attention pages, and mission-authored documentation.

## What this does not govern

Code, code comments (governed by the engineering principles in
AGENTS.md), quoted evidence (log excerpts, review findings, error text
are reproduced verbatim), and third-party text.

## Enforcement

Advisory only. `spec_gate` surfaces named findings with quoted excerpts
so the planner can fix them in the next revision; nothing blocks on
prose. Prose judgment stays human — the detector names evidence, exactly
as the no-ai-slop skill's detect mode prescribes.
