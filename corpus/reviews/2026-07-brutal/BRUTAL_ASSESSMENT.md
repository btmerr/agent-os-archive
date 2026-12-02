# Brutal assessment preserved as implementation constraints

## Current state

Agent OS v1 is a sophisticated private change-control system with a strong authority model, real worktree/process engineering, a useful artifact graph, independent review, evidence, receipts, and a coherent cockpit. It is not missing the broad supervisory features previously assumed.

## Stop-ship gaps

1. **Security claims outrun containment.** Current network controls are provider-tool controls, reads remain broad, Grok and Hermes lack equivalent containment, and verification executes agent-modified code on the host.
2. **Workflow authority is not transactionally enforced.** State writes, admission, leases, polling, retry, cancellation, and effects require compare-and-swap, epochs, durable leases, an outbox, restart-safe workers, and race testing.
3. **Review can be incomplete.** Truncated diffs and failed Git inspection must never produce an approvable evidence set.
4. **Integrity is incomplete.** The current chain does not commit all metadata or asserted relationships and is not signed or externally anchored.
5. **Architecture is concentrating risk.** MissionService owns too many domains, and adapter safety properties are implicit.
6. **Intelligence is overnamed.** Routing is static policy, prior-art is lexical retrieval, skillscan is token clustering, impact is graph closure, and scoreboard is operations telemetry.
7. **Empirical proof is missing.** The system must show that its complexity improves correct outcomes and reduces attention relative to direct agents.

## Strategic conclusion

Do not compete on launching more agents. Make the exact authority, complete independent review, causal provenance, exact-head delivery, and independently verifiable evidence impossible to fake or accidentally bypass.
