---
title: Native PostgreSQL proof tool purposes 2
source: repo
fetched: 2026-11-08
kind: research
applies: planning, review
---

# Scope

This shard records 73 individually inspected tool roles. The coordinator compared each module declaration with its complete top-level function/interface and import index and selected assertion bodies. This is explicit structural and excerpt review, not a claim that every algorithm line was read. The record symbols identify the responsible entry points.

The common PostgreSQL fixture creates a private cluster; supporting check functions often accept a caller-supplied graph, service or administration connection. That parameter boundary matters: a helper name alone is not containment. Development artifact, source-bundle and maintenance-snapshot utilities read supplied source state and create retained capture data, rather than acting as pure unit tests. These roles were recorded separately.

# Disposition

Keep the specialized proof and fixture files. Their different assertions and callers are not interchangeable merely because they share setup. Common setup already lives in postgres_rehearsal and native fixture helpers. No additional deletion or refactor is justified from repeated setup names alone. No production command, provider, migration or test was executed by this review.

# Maintenance

When a covered tool changes, compare its purpose and direct imports, update affected source evidence after review, and run the existing focused behavioral proof for its changed responsibility. Empty supplemental proof lists mean no additional unittest module was independently assigned by this purpose review; they do not remove existing release-gate command proofs.
