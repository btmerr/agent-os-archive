---
title: Release productization
source: repo synthesis
fetched: 2026-08-25
topics: release, onboarding, packaging, naming
kind: research
corpus_status: current
---

# Release productization

Status: **dormant and not queued**

## Outcome

A new operator can install Agent OS without cloning the repository, complete a
guided scratch-repository Build, understand the evidence, and remove or update
the product safely.

The future package includes Homebrew and uvx/pipx paths, a short quickstart,
engine/auth detection, a deterministic first-run demo, versioned releases,
changelog and update notices, uninstall/state-preservation guidance, a final
license decision, and the product-name/trademark decision required before
public distribution.

## Boundaries

- Do not publish, rename, or change the license without a fresh owner decision.
- No silent updates or telemetry.
- Installation proof must use clean supported accounts, not the developer
  checkout.

## Source and adjacent work

- `corpus/research/2026-07-release-research.md`, W3–W4 and naming scan.
- Commercial onboarding is separate in
  [04-hosted-commercial-foundation.md](04-hosted-commercial-foundation.md).
- The historical AOSV1-085–091 packets are evidence, not reusable backlog.
