const DEFAULT_REPOSITORY = "Agent OS";

function repositoryName(record) {
  if (record.repository?.slug) return record.repository.slug;
  const value = record.repository || record.repository_root;
  if (!value || typeof value !== "string") return DEFAULT_REPOSITORY;
  return value.replace(/\/+$/, "").split("/").pop() || DEFAULT_REPOSITORY;
}

function relativeAge(value) {
  const time = Date.parse(value || "");
  if (!Number.isFinite(time)) return "";
  const minutes = Math.max(0, Math.round((Date.now() - time) / 60000));
  if (minutes < 60) return `${minutes}m`;
  if (minutes < 1440) return `${Math.round(minutes / 60)}h`;
  return `${Math.round(minutes / 1440)}d`;
}

function titleFrom(record) {
  const value = String(record.title || record.text || "").trim();
  if (!value) return "Untitled Work";
  return value.length > 110 ? `${value.slice(0, 107).trimEnd()}…` : value;
}

export function normalizeSummary(record = {}) {
  return {
    ...record,
    id: String(record.id || record.work_id || ""),
    title: titleFrom(record),
    repository: repositoryName(record),
    age: record.age || relativeAge(record.updated_at || record.created_at),
  };
}

export function normalizeDetail(record = {}) {
  const summary = normalizeSummary(record);
  const sections = Array.isArray(record.sections)
    ? record.sections
    : Array.isArray(record.content?.sections) ? record.content.sections : [];
  return {
    ...summary,
    repositoryRoot: String(
      record.repository?.root || record.repository_root || "",
    ),
    subtitle: String(record.subtitle || record.summary || ""),
    draft: String(
      record.draft
      || record.content?.draft_question
      || record.work_revision?.note?.draft_question
      || "",
    ),
    revision: {
      id: String(record.revision?.id || record.source_ref?.id || ""),
      digest: String(record.revision?.digest || ""),
      number: Number(record.revision?.number || 1),
      created_at: record.revision?.updated_at
        || record.revision?.created_at
        || record.updated_at
        || null,
    },
    accepted_suggestions: Array.isArray(
      record.accepted_suggestions || record.content?.accepted_suggestions,
    )
      ? (record.accepted_suggestions || record.content.accepted_suggestions)
        .filter((suggestion) => suggestion?.id && suggestion?.text)
        .map((suggestion) => ({
          id: String(suggestion.id),
          text: String(suggestion.text),
          detail: String(suggestion.detail || ""),
        }))
      : [],
    undo_available: record.undo_available === true,
    suggestions: Array.isArray(record.suggestions)
      ? record.suggestions
        .filter((suggestion) => suggestion?.id && suggestion?.text)
        .map((suggestion) => ({
          id: String(suggestion.id),
          text: String(suggestion.text),
          detail: String(suggestion.detail || ""),
          question: String(
            suggestion.question_prompt || suggestion.question || "",
          ),
        }))
      : [],
    sections: sections
      .filter((section) => section && section.heading)
      .map((section) => ({
        heading: String(section.heading),
        body: section.body == null ? "" : String(section.body),
        items: Array.isArray(section.items) ? section.items.map(String) : [],
      })),
    // canvasState() reads content.canvas. Without it here every arrangement
    // round-tripped as an empty note view, so switching to Canvas announced
    // "saved" while persisting view: "note" — the view never survived a
    // reload (found by deployed-surface proof, 2026-07-31).
    content: {
      canvas: {
        view: record.content?.canvas?.view === "canvas" ? "canvas" : "note",
        items: Array.isArray(record.content?.canvas?.items)
          ? record.content.canvas.items.map(({ id, x, y }) => ({
            id: String(id), x: Number(x) || 0, y: Number(y) || 0,
          }))
          : [],
      },
    },
  };
}

export function normalizeList(payload = {}) {
  const records = Array.isArray(payload.items)
    ? payload.items
    : Array.isArray(payload.work) ? payload.work : [];
  return {
    items: records.map(normalizeSummary).filter((item) => item.id),
    pagination: payload.pagination || {},
  };
}

export const homeDraftKey = "agentos-work-draft";
export function noteDraftKey(id) {
  return `agentos-work-note-question:${id}`;
}
