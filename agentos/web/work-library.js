export function knowledgeRepository(record = {}) {
  if (record.repository?.slug) return String(record.repository.slug);
  const root = String(record.repository?.root || "");
  return root.replace(/\/+$/, "").split("/").pop() || "All repositories";
}

export function knowledgeAge(value) {
  const time = Date.parse(value || "");
  if (!Number.isFinite(time)) return "";
  const days = Math.max(0, Math.round((Date.now() - time) / 86400000));
  if (days === 0) return "today";
  if (days === 1) return "yesterday";
  if (days < 7) return `${days} days ago`;
  return new Intl.DateTimeFormat(undefined, {
    month: "short", day: "numeric", year: "numeric",
  }).format(new Date(time));
}

function humanize(value) {
  return String(value || "").replaceAll("-", " ").replaceAll("_", " ")
    .replace(/\b\w/g, (letter) => letter.toUpperCase());
}

function creatorLabel(value) {
  if (value === "agent-os") return "Agent OS";
  return humanize(value);
}

function sourceTypeLabel(value) {
  const labels = {
    manual: "Added manually",
    mission: "Build",
    build: "Build",
    review: "Review",
    decision: "Decision",
  };
  return labels[value] || humanize(value);
}

export function normalizeKnowledge(record = {}) {
  const provenance = record.provenance || {};
  return {
    ...record,
    id: String(record.id || ""),
    statement: String(record.statement || "Untitled Knowledge"),
    sourceStatement: String(record.source_statement || ""),
    detail: String(record.detail || ""),
    category: String(record.category || "Knowledge"),
    repositoryLabel: knowledgeRepository(record),
    recordedLabel: knowledgeAge(record.recorded_at),
    provenance: {
      ...provenance,
      creator: creatorLabel(provenance.creator),
      source_type: sourceTypeLabel(provenance.source_type),
    },
  };
}

export function normalizeKnowledgePage(payload = {}) {
  return {
    knowledge: Array.isArray(payload.knowledge)
      ? payload.knowledge.map(normalizeKnowledge).filter((item) => item.id)
      : [],
    pagination: payload.pagination || {},
  };
}
