# Issue tracker connector: deferred (roadmap C12)

Decision recorded 2026-10-29 for idea 01M3T453DF.

C12 asks Agent OS to connect one issue tracker, Linear or Jira, to the
existing work flow, and its first acceptance check sets the rule: choose the
tracker from observed customer workflow evidence, and if neither has
validated use, record the decision as deferred rather than invent demand or
build both.

There is no such evidence today. Agent OS has no outside users (owner note,
2026-10-09), and the owner's own work arrives as Ideas typed into the
cockpit, the Brain, or GitHub issues read by hand. Neither Linear nor Jira
appears in any recorded workflow.

So the connector is deferred. What would reopen it:

- a customer or the owner tracking real work in Linear or Jira, with the
  operations they need (import one selected issue; link the verified result
  back through a separately authorized write);
- at that point, build only that tracker, with versioned source text that
  cannot silently change approved scope, issue text treated as untrusted
  data, least-privilege access, and no write back without its own
  authorization.

Until then, a GitHub issue is turned into work by queuing an Idea with its
URL and text, which keeps the same untrusted-data and approval rules.
