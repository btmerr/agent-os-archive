---
title: AI action review interface — UI Potion
source: https://uipotion.com/potions/patterns/ai-action-review
fetched: 2026-09-08
reverify: 90
topics: approval, action-preview, partial-completion, accessibility
kind: research
corpus_status: current
applies: planning, review
paths: agentos/web/work.js, agentos/build_product.py, apps/ios
---

# AI action review interface

Source: [AI Action Review Pattern](https://uipotion.com/potions/patterns/ai-action-review), retrieved September 8, 2026. An interface pattern, not backend authorization guidance.

## Source findings

Use stable action identities, consequence previews, affected objects, and understandable reversibility. Distinguish review, approval, execution, partial completion, and failure. Preserve completed results and revision drafts. Waiting for a person should look idle. Keep keyboard access, focus, announcements, and mobile controls usable. Offer undo only when an actual reversal exists.

## Agent OS interpretation

Build on the current Build view's approval/start distinction and saved revision drafts in `agentos/web/work.js`. A useful extension is an action outcome receipt showing confirmed effects, unresolved effects, and precisely what recovery will do. Keep web and native views on the same server contract.

## Limits

UI state cannot authorize execution. Selected-action approval and retry require dependency checks and safe execution semantics before becoming controls. Extra confirmations should follow an actual authority boundary, not a generic risk badge. Do not imply that reversing local state retracts an already observed external effect.
