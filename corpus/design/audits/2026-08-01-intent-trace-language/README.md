# Intent trace criterion language

## Finding

An incomplete trace said `1 accepted criterion` directly above `1 trace link
is still missing`. In Agent OS, the criterion was accepted into the bound
specification; it had not necessarily been satisfied. To a product user,
“accepted” read as a success verdict and contradicted the missing-evidence
warning.

## Repair

- Native and web now use the conventional product term `acceptance criterion`
  / `acceptance criteria`.
- Empty-state, summary, section heading, detail, and accessibility copy use
  the same term.
- Evidence status remains independent and explicit; missing links continue to
  say that activity is not proof.

## Evidence

- iPhone Build result shows
  `1 acceptance criterion` beside the unchanged missing-link warning.
- iPad Builds was
  relaunched and recaptured after review found that its older proof artifact
  still showed the retired `accepted criterion` phrase.
- iPhone Intent Trace
  and iPad Intent Trace
  cover the detailed evidence hierarchy.
- The full desktop/compact Work browser harness and focused native/web copy
  contracts pass.

The native captures are iOS Simulator evidence; link opening and assistive
technology interaction remain outside this locked-host pass.
