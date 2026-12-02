# Compact web History search

## Finding

Compact History permanently placed a separate `Clear` button beside an empty
search field. The inert action consumed scarce horizontal space and made the
search control narrower before the owner had entered a query.

## Disposition

Closed. The existing text-search pattern remains unchanged, but `Clear` is now
contextual: it is hidden and disabled while the field is empty, becomes visible
and operable as soon as a query exists, and returns to the hidden state after it
clears the query. This also keeps the control out of keyboard and screen-reader
navigation when it has no action to perform.

## Proof

`tools/verify_command_center_browser.py` exercises the initial empty state, the
queried state, and the cleared state at desktop and compact widths. It also
retains the existing compact-height, no-overflow, keyboard-open, story-first,
localized-time, and lineage checks. The refreshed compact History capture shows
the full-width empty search field without an inert trailing action.
