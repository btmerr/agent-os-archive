---
title: Runtime and test purpose review 007 shard 008
source: repo
fetched: 2026-11-08
kind: research
corpus_status: current
applies: planning, review
---

# Scope

Assigned browser assets 211–240 reviewed at a107f1d6af1a493eb01e59f67cd8278fd26aa1ca. All 30 records have source-backed catalog meaning.

This is a purpose audit, not an executed UI or security audit. Selected source ranges and full reads are listed individually. Both icons were viewed. The force-graph dependency was identified from its UMD header, renderer tail, local loader and matching provenance hash; its complete minified body was not read.

| Path | Source read | Inspected responsibility |
| --- | --- | --- |
| `agentos/web/governance-auth.html` | full [[1, 48]] | Expose staged passkey/recovery-code controls and explicit workspace-access status with no-referrer metadata. |
| `agentos/web/governance-auth.js` | full [[1, 47]] | Consume enrollment capability from the fragment, remove it from browser history and keep ceremonies/codes in memory while using same-origin HttpOnly-cookie APIs. |
| `agentos/web/graph-time-lapse.js` | full [[1, 212]] | Keep both link endpoints in the visible node set, disclose selections beyond the cutoff and disable playback under reduced motion. |
| `agentos/web/icon-180.png` | Complete image viewed; PNG header inspected [] | Display the green triangular Agent OS mark on a dark square for small installed-app identity. |
| `agentos/web/icon-512.png` | Complete image viewed; PNG header inspected [] | Display the same green triangular mark on a dark square at the large application-icon size. |
| `agentos/web/index.html` | Section/dialog/script inventory and excerpts [[1, 60], [340, 371]] | Host Brain, Mission, Decision, planning, history, graph and system targets with responsive navigation and direct notification destinations. |
| `agentos/web/manifest.webmanifest` | full [[1, 15]] | Set /work as both app id and start URL while keeping navigation scope at the site root. |
| `agentos/web/pulse.css` | Stylesheet excerpts [[1, 65], [240, 292]] | Use shared metric colors and convert wide engine tables into labeled mobile cards while retaining reduced-motion settings. |
| `agentos/web/pulse.html` | full [[1, 181]] | Host current Builds, delivery measures, stage evidence, owner interventions, engine intervals, knowledge insights and provenance-backed ship history. |
| `agentos/web/pulse.js` | full [[1, 265]] | Keep missing prices or low-sample estimates explicit and preserve historical snapshots with a stale banner when refresh fails. |
| `agentos/web/settings.html` | Function inventory and excerpts [[425, 498], [753, 789]] | Queue desired values FIFO, reject stale responses for display and restore confirmed server truth after failed writes. |
| `agentos/web/shared.js` | full [[1, 64]] | Make Decision answerability depend on online status and a recent confirmed read, while preserving unknown payment facts. |
| `agentos/web/status.html` | Function inventory and controller excerpts [[110, 209]] | Poll infra-status, distinguish absent/stale watchdog evidence and present current pipeline identities without invoking recovery actions. |
| `agentos/web/style.css` | Section and media-rule inventory with excerpts [[1, 55], [535, 581]] | Define light/dark tokens, private font faces, desktop zones and mobile tabs with explicit reduced-motion overrides. |
| `agentos/web/vendor/VENDOR.md` | full [[1, 47]] | Pin force-graph 1.51.4 to an exact checked-in hash and explain the local versioned loader contract. |
| `agentos/web/vendor/force-graph.min.js` | First 450 and last 650 characters, full-file hash, caller inspection [] | Expose ForceGraph without a CDN request; the exact bytes match the VENDOR.md 1.51.4 pin. |
| `agentos/web/work-agent-review.js` | full [[1, 72]] | Retain unconfirmed request identity, poll/cancel review jobs and disable proposal use when source or evidence changed. |
| `agentos/web/work-api.js` | Export inventory and excerpts [[1, 102], [178, 221]] | Bind revisions and delivery to digests, attach supplied CSRF headers and restrict recovery requests to known server action routes. |
| `agentos/web/work-build-explanation.js` | full [[1, 97]] | Keep unrecorded facts explicit and show retryable load errors without deriving a new Build state. |
| `agentos/web/work-builds.js` | Export inventory and excerpts [[21, 101], [138, 174], [328, 406]] | Preserve server-projected state and expose exact approval/proof gaps; show recovery controls only for matching eligible server actions. |
| `agentos/web/work-comparison.js` | Entry inventory and excerpts [[1, 18], [50, 72], [89, 110]] | Preserve selections and request identity across uncertain saves, recheck exact record digests and require an explanation before linking. |
| `agentos/web/work-idea-draft.js` | Entry inventory and excerpts [[9, 32], [113, 166]] | Retain unsaved edits and revision bindings across conflicts; saving a draft does not queue work. |
| `agentos/web/work-library-freshness.js` | full [[1, 6]] | Treat every supplied non-current evidence status as requiring recheck while retaining original proposals and edits. |
| `agentos/web/work-library-organizer.js` | Entry inventory and excerpts [[9, 44], [71, 84], [114, 145]] | Retain selected materials across failures, bind candidate sources to digests and recheck changed exact excerpts before review or promotion. |
| `agentos/web/work-library-sections.js` | Entry inventory and excerpts [[1, 18], [30, 42], [60, 82]] | Distinguish historical, superseded, unverified and changed references; retain attach request identity for safe retry. |
| `agentos/web/work-library-sources.js` | Entry inventory and excerpts [[1, 11], [40, 92]] | Hash selected originals, resume missing upload chunks with the same request and preserve user details when source operations cannot be confirmed. |
| `agentos/web/work-library.js` | full [[1, 66]] | Preserve source statement and provenance facts while filtering records without identity. |
| `agentos/web/work-materials.css` | Section/media inventory and excerpts [[1, 24], [235, 262]] | Use a split source-list/reader layout on wide screens and a focused reader view with collapsible filters on phones. |
| `agentos/web/work-materials.js` | Entry inventory and excerpts [[39, 78], [89, 116], [148, 175], [188, 215]] | Keep source freshness and extraction limits visible, reject stale async render results and preserve exact version identity in navigation. |
| `agentos/web/work-notifications.js` | Entry inventory and excerpts [[56, 76], [161, 222]] | Save changed values independently, retain refused inputs and show partial-save outcomes and immutable interruption rules. |


# Validation and limits

The existing optional reader and corpus metadata parser validate this shard. Tests are cited as existing proof references, including backing API contracts, but were not run. Empty proof lists mean no focused test is claimed for that exact asset.
