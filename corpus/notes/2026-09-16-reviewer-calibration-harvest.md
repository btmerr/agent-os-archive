---
title: Reviewer-calibration harvest, first run (2026-09-16)
source: repo
fetched: 2026-09-16
topics: reviewer calibration, adjudication, promotion readiness
---

# Reviewer-calibration harvest, first run

Idea 01M26TFAVD asked for the first versioned reviewer-calibration corpus
harvested from settled missions. This note is the harvest report.

## What was run

`agentos.calibration.harvest_calibration` over the live native graph,
read-only, on 2026-09-16 at 16:15Z (PostgreSQL store, project
`btmerr/agent-os-v1`). The adjudication scan now goes through the shared
kind-indexed selector, so it runs on the native store as well as on a
SQLite snapshot.

## What it found

| Measure | Count |
| --- | --- |
| Missions settled MERGED | 429 |
| Missions settled FAILED | 43 |
| Binding and shadow Review nodes | 575 (55 shadow) |
| Durable adjudications (`reviewer_calibration_adjudication`) | 0 |
| Harvested cases | 0 |
| Exclusions | 0 |

Readiness on the committed corpus: not ready, reasons `empty_corpus`,
every category missing, no train or held-out cases. That is the truthful
result: the corpus holds only cases whose hidden verdict was adjudicated by
the owner or an independent adjudicator, and no such adjudication has ever
been recorded. Nothing was fabricated and the case file is unchanged.

## What produces real cases

Each adjudication is one `Evidence` node of kind
`reviewer_calibration_adjudication` bound to an exact mission, run and
binding review (their ids and digests), the candidate head and evidence,
the defect category, severity, the hidden verdict, and the adjudicator's
provenance (`human_owner` or `independent_adjudicator`). The harvester
turns each into a versioned case, splits train and held-out by mission id,
and reports category coverage. Mechanical labels never make the corpus
ready.

The owner action that remains: adjudicate a handful of settled reviews,
ideally across the eight categories, then re-run the harvest and commit the
case file. Until then promotion readiness stays unmeasured by design.
