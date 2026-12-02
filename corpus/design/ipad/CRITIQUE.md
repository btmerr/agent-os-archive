---
title: DIVERGENCE-ONLY — adversarial critique of the iPad reference boards
status: divergence-only; parked July 2026 snapshot, not refreshed while design work is outside Agent OS (owner ruling 2026-10-31)
source: gpt-image-2 landscape boards plus four adversarial critics (platform / density / interaction+safety / truth+craft), 2026-07-21
fetched: 2026-07-23
reverify: 180
origin_images: PR #104, commit 95323ca250a1085f6c227ab29945f0ea9948e48f
origin_critique: PR #105, commit fd09723a5f57c763891279d48cfbad61767ac3c6
origin_comp: PR #105, commit 9362db79c125e61c245e75acdf7e2f8fd3da847c
topics: ipad, critique, adversarial, fabrication, anti-exemplar, divergence-only
---

# DIVERGENCE-ONLY — iPad anti-exemplar pack

> Reference material only. Nothing in this directory is a product
> specification, approved design, source of product truth, or implementation
> instruction. Every artifact must remain labeled **DIVERGENCE-ONLY** when
> copied, rendered, or discussed.

This pack preserves a useful failure: polished generated images made several
interaction ideas legible while fabricating the product, its evidence, and its
operational facts. Use the images to sharpen critique and to recognize failure
patterns. Do not imitate their content or styling.

## Artifact manifest and provenance

All four PNGs were generated with `gpt-image-2` through the direct OpenAI
Images API on 2026-07-21 at 1536×1024. The files below are byte-identical to
PR #104 commit `95323ca250a1085f6c227ab29945f0ea9948e48f`.

| Artifact | SHA-256 | Useful signal | Known fabrication / defect |
|---|---|---|---|
| `divergence-only/ipad-decision-desk.png` | `43ac4064f582783bd4a0b32cd363a099e9dec02d7c4f153a74e3c02e07f66bc7` | Persistent list/detail decision composition | Models an MDM/Jamf console instead of Agent OS; one-tap approval lacks the real diff |
| `divergence-only/ipad-flight-deck.png` | `d34a58661aeae56ef81d6daa6603567f4d5146c8053135e5aec4a37a583f170b` | One-line lanes and visible stage progression | Counts do not reconcile; claims auto-merge for a repository without that grant; overloads amber |
| `divergence-only/ipad-provenance-canvas.png` | `da2a6e6b50f382f99c525aae3ae0592f961e90c8be82c56f4ad7f2886d6f7c91` | Lineage, rationale, and time-scrub ideas | Shows fabricated hashes and impossible event ordering; uses amber for ink and playhead |
| `divergence-only/ipad-perspective-flip.png` | `3940c96bec8621aee77b43f2e06b5d046867d4f5add9dc682f65fd00be596e2f` | Focused per-engine perspective | Invents precise subscription cost, human identities, and inconsistent product vocabulary |
| `ipad-app-comp.html` | source commit `9362db79c125e61c245e75acdf7e2f8fd3da847c` | An exploratory exercise testing Agent OS vocabulary and diff-first evidence | Every pattern and claim remains unvalidated; it is not an approved design or implementation instruction |
| `CRITIQUE.md` | source commit `fd09723a5f57c763891279d48cfbad61767ac3c6` | Four-lens critique and fabrication catalog | This successor adds provenance and removes the original claim that the comp was the specification |

The three portrait boards from PR #104 are intentionally excluded: they are
redundant, use the wrong aspect ratio, and contain stronger proof overclaims.
`corpus/TOOLBOOK.md` and all native application changes from the old PRs are
also intentionally excluded.

Four hostile critics used four lenses, each graded against vendored doctrine
and tagged REAL (build inherits) vs MOCKUP-ARTIFACT. Their shared finding about
these artifacts was: **the interaction prompts are useful to interrogate; the
gpt-image-2 execution is a seductive fabrication that cannot be trusted as
design or product evidence.** This is an attributed critique finding, not a
product or design direction.

## Signals the critics considered worth testing — hypotheses only
- The critics found five interaction prompts legible enough to evaluate — a
  machine reconstructed Decision Desk / Flight Deck / Provenance /
  Perspective Flip from a plain description. This is an observation about
  critique utility, not approval of the interactions or their expression.
- The critics highlighted the Flight Deck blocked row because it pairs a state
  with a cause ("migrations require review"). Whether that pattern belongs in
  Agent OS remains an unanswered product question.

## Four reported failures and proposed experiments — not requirements

1. **FAKE PRODUCT — Decision Desk is an MDM/Jamf console, not Agent OS**
   (truth critic #1). APNs config profiles, iOS fleet rollouts, Wi-Fi/TLS/
   privacy policies, "Delivered to Apple," delivery-truck Fleet icon. Objects
   absent from the hard-capped taxonomy (mission/idea/decision/run/review/
   receipt/evidence/engine). The crown-jewel approval surface modeling the
   wrong domain. The critics proposed testing a digest-bound Decision using a
   real mission, bounded diff, writable paths, verification result, reviewer,
   and verdict. That proposal is an unvalidated experiment, not a selected
   interface.
2. **WEB DASHBOARD, NOT NATIVE iPAD** (platform + density + craft critics).
   No Liquid Glass anywhere (opaque hand-painted chrome = anti-guidance);
   left icon-rails resemble a desktop activity bar rather than a native iPad
   control; branding occupies the window-control zone;
   every board frozen at one desktop size, no resize/compact survival; fat
   ~130px cards per agent prompted concern about higher-volume use. The critics
   proposed comparing a continuous-resize native prototype, a
   `.sidebarAdaptable` tab treatment, system materials, and denser list rows.
   Those are candidate experiments, not current design requirements.
3. **FALSE-CONFIDENCE APPROVE (safety)** (density + interaction + craft).
   Approve is one tap, irreversible ("deliver to Apple/fleet"), in the
   reassuring green, with NO diff shown — only counts + hashes + a green ✓ that
   certifies INTEGRITY (bytes are what they claim), not CORRECTNESS (a hostile
   config passes all ✓). The stage rail also pre-states "Delivered" before you
   approve. The critics saw a risk of muscle-memory rubber-stamping. They
   proposed testing inline bounded evidence, deliberate confirmation, visual
   separation of consequential and reversible actions, and distinct integrity
   and review claims. Product research has not yet established which, if any,
   of those interventions is appropriate.
4. **THE ONE RESERVED AMBER, OVERLOADED 4 WAYS** (ALL FOUR critics). Amber
   means selection cursor (Decision Desk) AND blocked (Flight Deck) AND Pencil
   ink AND the timeline playhead (Provenance). Four meanings = zero meaning;
   the critics found the attention signal ambiguous. Their unvalidated color
   hypothesis reserved amber for human attention or blockage and used quieter
   treatments for selection, ink, and playback. It remains a hypothesis to
   test for comprehension and accessibility, not a palette rule.

## Fabrications identified by the critics — not product evidence
- Fabricated non-random SHA-256 hashes under a green "✓ OK / Proof" block
  (periodic segments, one garbled glyph). These are image artifacts, not
  evidence of any Agent OS behavior.
- Physically impossible activity order (Perspective Flip): "Mission Started"
  timestamped AFTER events that depend on it.
- Fake cost precision: live "$0.0194 … $1.23/day" odometer + smooth sparkline
  for an imputed subscription cost. The values are invented and must not be
  read as telemetry.
- Counts that don't reconcile (Flight Deck: "4 RUNNING · 1 BLOCKED" across 4
  agents = 5 states; BLOCKED painted red in the counter, amber in the lane).
- "Shield: On — locally integrity-checked" — a shield + On/Off implies active
  security stronger than the sanctioned claim (lexicon violation).
- "Auto-merge blocked" on acme/payments — auto-merge is granted ONLY for
  btmerr/agent-os-v1; other repos get draft PRs and never attempt it.
- Human names (Jamie/Alex/Riley) on an agent-supervision product; three
  different products / rosters / wordmarks across the four boards (parity
  violation); garbled text ("retrry", "0 MB → 134 KB", "+87 −0").

## Reported craft gaps and unvalidated alternatives
- Critics described the boards as generic dark-SaaS with a default neon glow.
  This is a subjective critique, not a mandate for a particular aesthetic.
- Critics found that proportional type obscured distinctions between prose
  and machine values. They proposed testing tabular mono for selected machine
  data and proportional type for prose; readability and accessibility testing
  would decide whether that distinction helps.
- Critics thought cyan-teal competed with the attention color. They proposed
  testing a quieter healthy-state treatment and a more constrained attention
  palette. No color assignment in this pack is approved or accessibility
  validated.
- Critics saw the provenance canvas as a decorative flowchart whose claimed
  pinch and scrub interactions were not demonstrated. The pack makes no claim
  about what graph interaction should replace it.

## The meta-lesson (why this matters beyond these four images)
These AI-generated mockups demonstrate that visual polish can conceal a fake
product, fake proofs, and inconsistent attention semantics. The critics used
vendored doctrine and REAL-vs-MOCKUP-ARTIFACT tagging to expose those defects.
That review method is one candidate safeguard, not a validated or mandatory
design process. References may inform critique; they never decide.

## Hand-built alternative exercise — still DIVERGENCE-ONLY
`corpus/design/ipad/ipad-app-comp.html` is an exploratory HTML comp that tests
several alternatives raised by the critics using illustrative Agent OS
vocabulary and fabricated data. It is retained beside the failed images so a
reviewer can compare hypotheses about claims and hierarchy. None of its
patterns has been validated or selected. It is not an approved design or an
implementation instruction. Render it with `?theme=dark|light`.
