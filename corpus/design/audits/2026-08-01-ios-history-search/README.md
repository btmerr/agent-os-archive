# Native History search parity

## Finding

History can grow across many loaded and paginated settled missions, but the
native collection had no way to find a prior Build. Work, Builds, Library,
Backlog, and the web History surface already used search, making native
History the outlier.

## Repair

- Added the standard SwiftUI searchable presentation with the focused prompt
  `Search History`.
- Search matches the user-facing title, displayed state, and repository across
  the missions already loaded on the device.
- A standard no-results state replaces an empty list when the query has no
  match.
- Older-page loading remains available below the filtered collection, so
  search does not imply that unloaded history was searched.

## Evidence

- iPhone History shows
  the native search affordance with the settled mission rows.
- The generic iPhone simulator build succeeds.
- Focused native contracts cover the query, filtered collection, no-results
  state, and retained pagination footer.

The screenshot is iOS Simulator evidence. Text entry and VoiceOver search
interaction remain outside this locked-host pass.
