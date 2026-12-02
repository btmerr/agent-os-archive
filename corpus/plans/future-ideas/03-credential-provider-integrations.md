---
title: Credential-provider integrations
source: repo synthesis
fetched: 2026-08-25
topics: onecli, akeyless, credentials, provider certification
kind: research
corpus_status: current
---

# Credential-provider integrations

Status: **dormant and not queued**

## Outcome

Implement equal, customer-controlled OneCLI and Akeyless adapters behind one
reviewed `SecretRef` contract. Fly jobs receive one-job authorization or
network-layer injection, never raw reusable credentials. Each engine version,
authentication mode, connector, broker, placement, and data path is separately
certified before it becomes available.

The future work also obtains written subscription-use guidance from model
providers and completes the technical, threat-model, and commercial review of
both credential providers.

## Boundaries

- OneCLI remains customer-hosted; do not fork its cryptography.
- Akeyless requires Hybrid SaaS with a customer-held fragment.
- Never copy, export, display, or fail over a secret between providers.
- Apple signing material stays on an owned Mac.

## Adjacent queued work

Reuse the queued customer-owned model connector (`01M0XJ3JWE…`), authority
compiler (`01M0XJ3HN3…`), and external-mutation broker (`01M0XJ3KN0…`). Those
Ideas do not implement OneCLI or Akeyless themselves.

Primary source: `corpus/research/2026-08-12-commercial-release-roadmap.md`,
phases 0, 2, and 3.
