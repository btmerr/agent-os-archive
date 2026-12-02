# Engine-mix language parity audit

## Outcome

Engine selection metadata now reads as an owner-facing explanation across web
and native surfaces. Missing routing observations no longer render as `?`, and
the implementation shorthand `plan … · execute … · review … · auto` is
replaced with `Planning`, `Execution`, and `Review` phrases that distinguish an
automatic choice from a chosen one.

## Finding and disposition

| Priority | Finding | Disposition |
|---:|---|---|
| P2 | History detail rendered `plan unrecorded · execute ? · auto · review independent order · explicit`, combining an unexplained question mark with internal routing shorthand. Native planning rows used the same raw phase vocabulary. | Fixed in both consumers. Missing execution now says `Execution automatic`; unavailable planning says `Planning not recorded`; review fallback says `Review independent order`; recorded automatic or chosen engines retain that distinction in plain language. |

## Verification

- Desktop and compact History detail browser interaction — PASS.
- Shared web/native source contracts cover every fallback phrase and reject the
  former `?` placeholder.
- Native visual expansion of the exact-specification disclosure remains an
  explicit simulator omission; the shared `EngineMix.line` contract is green.
