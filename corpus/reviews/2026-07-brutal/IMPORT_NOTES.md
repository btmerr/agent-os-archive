# Import and dogfooding guidance

The packets are intended to be queued individually through Agent OS rather than pasted into one giant build plan.

Recommended process for each packet:

1. Queue the task title and Objective as an Idea.
2. Attach the full packet as planning context.
3. Require the Oracle to inspect the current repository and propose the minimal actual writable paths and verification commands.
4. Reject any proposal that bundles unrelated task IDs or adds frameworks, tests, roles, adapters, or UI surfaces not required by the packet.
5. Keep dependencies enforced. A task may be researched early, but should not execute before its listed dependencies unless a recorded exception explains why the dependency no longer applies.
6. Preserve the task ID in the Mission, branch, PR title/body, and evidence pack so completion can be traced back to this library.
7. Mark completion only from observed merged evidence, not from an agent summary.

The JSON and NDJSON files can be used to build an importer later, but no import mutation is performed by this archive.
