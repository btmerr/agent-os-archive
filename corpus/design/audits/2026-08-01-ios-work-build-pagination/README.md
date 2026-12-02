# Native Work and Builds cursor pagination

## Finding

The Work and Builds product APIs already returned stable opaque cursors and
the web product already exposed older pages. Native iPhone and iPad decoded
only the first arrays and discarded pagination, silently hiding every Work or
Build after the first 50.

## Repair

- Native Work and Builds decode the shared cursor envelope and show a standard
  `Load older` list row only when `next_cursor` exists.
- Each request passes the opaque cursor back unchanged, appends only unseen
  identities, retains ordering, and removes the row when the server reports no
  next page.
- Loading disables the control and names the in-progress operation. Failure
  preserves the current list, keeps the cursor, and adds a human-readable
  error so the same row remains a safe retry.
- iPad keeps selection and detail in place while the sidebar grows. Build
  scope and search continue filtering the accumulated server-owned rows.
- Web Work and Builds now use the same truthful `Load older` verb as native.
  The previous `Show older` copy incorrectly suggested that the cursor-backed
  records were already present locally. Loading and retry copy remain explicit.

## Evidence

- iPhone Work first page
- iPhone Work after older page
- iPhone Builds first page
- iPhone Builds after older page
- iPad Work split
- iPad Builds split

The simulator proof fixture returns one stable next page for each collection.
Debug launch bindings call the real native loaders; the iPhone expanded
captures show older records appended and completed controls gone, while the
iPad captures preserve selection beside the first-page control. The iPad
Builds image was later replaced after the stored frame was found to contain
transient duplicated title chrome and omit established search/scope controls;
the settled capture retains the complete sidebar and Load older Builds action.
The generic simulator build and focused native/API contracts pass.
The production web harness also requires `Load older Work` and `Load older
Builds` at desktop and compact widths before exercising both cursor paths.

## Explicit omissions

The locked host prevented a direct finger tap and VoiceOver announcement
inspection. Native error branches retain content and cursor in source and
focused contracts, while the existing production web loaders already have
browser-exercised cursor recovery. These captures are simulator evidence, not
physical-device proof.
