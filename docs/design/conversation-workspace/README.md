# Agent OS conversation workspace

Design study requested by Brian on 14 September 2026: deeply research how to build excellent interfaces with agents, then design a new Agent OS web interface that closely resembles ChatGPT and draws on other established agent tools.

## Open the work

- [Working preview](http://127.0.0.1:8794/preview/)
- [Editable Figma design](https://www.figma.com/design/FIGMA_FILE_KEY_2?node-id=17-334): ten screens, light and dark color modes, native text and vectors, reused action components, and 42 navigation links.
- [Research reading page](research.html), PDF report, and [Markdown source](research.md): approximately 3,600 words with 15 sources and references.
- Figma screen manifest and [inspected screenshots](proof/).

## Scope and decisions

This is a new design proposal and an interactive preview. It does not replace the production frontend or change the current design authority.

Keep the current Work / Builds / Library model. Keep Note and Canvas inside a Work item. Preserve authority, result provenance, accepted revisions, review, and recoverable failure. Use ChatGPT as the visual reference: quiet navigation, a generous center column, a clear composer, and restrained monochrome surfaces. Use a persistent result pane inspired by ChatGPT Canvas and Claude Artifacts, with review patterns from coding tools.

All preview work items, messages, statuses, files, and actions use labeled example data. There are no production API calls or real agent runs.

## Working behavior

The preview includes new Work, conversation, project selection, attached references, an editable Note, a three-step first-run example on Canvas, frame selection and movement, zoom, targeted notes, Build filtering, handoff and cancellation, a pending decision, stopping and recovery, review, acceptance into Library, Library filtering, search, note download, renaming, and appearance settings.

Drafts, notes, and example results persist in the browser. Open views have stable hash routes. Changes synchronize between preview tabs. Search uses Command K or Control K. Escape closes the current layer and returns focus. Canvas title bars support arrow keys, with Shift for a larger movement.

## Verification

Inspected the running interface at 1440 × 900, 1280 × 720, and 390 × 844. The focused browser checks covered:

- New Work, canceled handoff, an example Build, and stopping it.
- Saved drafts and edited notes across view changes and reload.
- Search with no matches, recovery to a matching result, and Build and Library filters.
- Decision deferral and acceptance.
- Connection loss, disabled sending, reconnect, and retained drafts.
- Preview retry with the draft intact.
- All three steps of the Canvas example, keyboard frame movement, and feedback.
- Result acceptance and persistence after another tab navigated and the page reloaded.
- Compact navigation, background focus isolation, Escape focus return, and closing Canvas without losing the draft.
- Light and dark appearance, selected text-color contrast, and an empty browser error log.

JavaScript syntax and Git whitespace checks pass. Figma renders were inspected, missing fonts were resolved, and the final text inventory reports no missing fonts. The import's solid icon boxes were replaced with native Lucide vectors; result-card sizing and primary actions were corrected against the browser.

This is design and browser verification. It is not user testing, a full accessibility audit, a live agent execution test, or production API verification. The report identifies the existing API seams and remaining production integration work. The Canvas dot grid remains a browser rendering detail; Figma preserves its editable objects and selection state.

## Run locally

The preview uses the repository's plain HTML, CSS, and JavaScript approach. It needs no install or build step.

```sh
python3 -m http.server 8794 --bind 127.0.0.1 --directory /Users/owner/agent-os-v1/docs/design/conversation-workspace
```

Then open `http://127.0.0.1:8794/preview/`. The server was started during this task. Settings provides a reset for the disposable example workspace.

`render_report.py` regenerates the reading page and PDF with Python and ReportLab. It only reads this design study and writes its two report artifacts.

## Task completion

Research, the editable design, the working preview, and focused verification are complete. The implementation is isolated in this directory. Existing unrelated edits in skills, AGENTS.md, docs/plans, and output were preserved. No production files, API state, release gates, billing, or Figma sharing permissions were changed.
