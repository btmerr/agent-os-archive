# Small-iPhone decision audit

## Scope

The current native app was built and exercised on the 375 × 667 point
`AgentOS UX SE` simulator against the disposable Work product fixture. Fresh
captures cover the Work collection, New Work sheet, Builds collection, Build
detail, and the Build decision sheet. The changed decision state was also
recaptured on iPhone 17e, accessibility XXL, and the 13-inch iPad simulator.

## Finding and disposition

| Finding | Severity | Before | Disposition |
|---|---:|---|---|
| The native Review Build sheet led with the full implementation evidence pack. On the smallest supported iPhone, the question, consequence, and every answer were below a full screen of technical detail. | P1 | Before | Fixed locally. The question, ignored consequence, and human action labels now lead; the exact specification and secondary decision detail use standard disclosures. |
| Three decision buttons were compressed into one row on compact screens, wrapping even the primary `Approve` label. | P1 regression caught during visual iteration | Smallest-iPhone recapture | Fixed locally with an adaptive action group: compact widths stack readable 44-point controls, while the iPad form sheet keeps a concise row. |
| At accessibility XXL, the decorative pause icon reserved a wide label column and forced the consequence into one- and two-word lines, pushing the owner actions farther from the question. | P1 accessibility | Current proof review | Fixed locally. The consequence remains explicit text, while its redundant decorative icon is omitted only at accessibility sizes so the sentence receives the full card width without shrinking type. |

## Result

Repaired smallest-iPhone decision

The repaired hierarchy matches the compact web Build decision: the owner can
understand the choice and act before opening implementation evidence, while
the digest-bound specification remains available without semantic loss.

## Additional current-run captures

- Work collection
- New Work sheet
- Builds collection
- Build detail

These states retained native navigation, standard search and add affordances,
readable list rows, and scroll-contained detail on the smallest viewport. No
additional layout blocker was found in this bounded pass.

## Interaction proof and limits

- The debug launch fixture opened each named destination against a disposable
  local server; no live graph data was changed.
- The exact decision presentation was rebuilt and recaptured at compact,
  standard iPhone, accessibility XXL, and regular-width iPad sizes.
- This is simulator evidence, not physical-device proof.
- Direct touch activation, disclosure expansion, VoiceOver speech order, and
  answer submission were not exercised. Swift action bindings and existing
  API contract tests cover wiring, but those device interactions remain open
  evidence.
