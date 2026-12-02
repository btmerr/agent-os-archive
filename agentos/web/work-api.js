export class WorkAPIError extends Error {
  constructor(message, status = 0, payload = null) {
    super(message);
    this.name = "WorkAPIError";
    this.status = status;
    this.payload = payload;
    this.code = typeof payload?.error === "string" ? payload.error : payload?.error?.code;
  }
}

async function request(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: {
      Accept: "application/json",
      ...(options.body ? { "Content-Type": "application/json" } : {}),
      ...options.headers,
    },
  });
  const payload = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = typeof payload?.detail === "string"
      ? payload.detail
      : typeof payload?.error?.detail === "string"
        ? payload.error.detail
        : "";
    throw new WorkAPIError(
      detail || (response.status === 404 ? "Record not found" : "Request failed"),
      response.status,
      payload,
    );
  }
  return payload;
}

export function listWork({ limit, cursor } = {}) {
  if (limit == null && !cursor) return request("/api/v1/work");
  const query = new URLSearchParams();
  if (limit != null) query.set("limit", String(limit));
  if (cursor) query.set("cursor", cursor);
  const suffix = query.size ? `?${query}` : "";
  return request(`/api/v1/work${suffix}`);
}

export function deliverBuild(id, bindingDigest, csrf) {
  return request(`/api/v1/missions/${encodeURIComponent(id)}/deliver`, {
    method: "POST", headers: { "X-Agentos-Csrf": csrf },
    body: JSON.stringify({ binding_digest: bindingDigest }),
  });
}

export async function getWork(id) {
  for(let attempt=0;attempt<3;attempt++) {
    try{return await request(`/api/v1/work/${encodeURIComponent(id)}`);}
    catch(error){
      if(attempt===2||error.status!==503||error.payload?.error!=='read_unavailable')throw error;
      await new Promise(resolve=>setTimeout(resolve,250*(attempt+1)));
    }
  }
}

export function reviseWork(workId, {
  draft = "",
  content = null,
  base_revision_digest,
  csrf,
} = {}) {
  // A caller revises the draft OR passes an explicit content patch (the
  // Canvas arrangement). Ignoring `content` and always sending
  // draft_question meant canvas saves never reached the server at all AND
  // blanked the creator's draft question on every view switch. revise merges
  // only the keys present, so the patch is forwarded exactly as given.
  return request(`/api/v1/work/${encodeURIComponent(workId)}/revisions`, {
    method: "POST",
    headers: csrf ? { "X-Agentos-Csrf": csrf } : {},
    body: JSON.stringify({
      base_revision_digest,
      content: content || { draft_question: String(draft) },
    }),
  });
}

export function acceptSuggestion(workId, suggestionId, baseRevisionDigest, csrf) {
  return request(
    `/api/v1/work/${encodeURIComponent(workId)}/suggestions/${encodeURIComponent(suggestionId)}/accept`,
    {
      method: "POST",
      headers: csrf ? { "X-Agentos-Csrf": csrf } : {},
      body: JSON.stringify({ base_revision_digest: baseRevisionDigest }),
    },
  );
}

export function undoWork(workId, baseRevisionDigest, csrf) {
  return request(`/api/v1/work/${encodeURIComponent(workId)}/undo`, {
    method: "POST",
    headers: csrf ? { "X-Agentos-Csrf": csrf } : {},
    body: JSON.stringify({ base_revision_digest: baseRevisionDigest }),
  });
}

export function brainStatus() {
  return request("/api/v1/brain/status");
}

export function listRepositories() {
  return request("/api/v1/repos");
}

export function createWork({ text, repository_root, csrf } = {}) {
  const body = { text: String(text || "").trim() };
  if (repository_root) body.repo_root = repository_root;
  return request("/api/v1/work", {
    method: "POST",
    headers: csrf ? { "X-Agentos-Csrf": csrf } : {},
    body: JSON.stringify(body),
  });
}

export function listBuilds({ limit, cursor } = {}) {
  if (limit == null && !cursor) return request("/api/v1/builds");
  const query = new URLSearchParams();
  if (limit != null) query.set("limit", String(limit));
  if (cursor) query.set("cursor", cursor);
  const suffix = query.size ? `?${query}` : "";
  return request(`/api/v1/builds${suffix}`);
}

export function getBuild(missionId) {
  return request(`/api/v1/builds/${encodeURIComponent(missionId)}`);
}

export function getNotificationTarget(kind, id) {
  return request(`/api/v1/notification-targets/${encodeURIComponent(kind)}/${encodeURIComponent(id)}`, {
    cache: "no-store",
  });
}

export function getBuildExplanation(missionId) {
  return request(`/api/v1/builds/${encodeURIComponent(missionId)}/explanation`);
}

export function acceptBuildResult(missionId, resultDigest, csrf) {
  return request(`/api/v1/missions/${encodeURIComponent(missionId)}/accept-result`, {
    method: "POST", headers: csrf ? { "X-Agentos-Csrf": csrf } : {},
    body: JSON.stringify({ result_digest: resultDigest }),
  });
}

export function getPlanningJob(jobId) {
  return request(`/api/v1/jobs/${encodeURIComponent(jobId)}`);
}

export function listPlanningJobs() {
  return request("/api/v1/jobs");
}

export function getConversation(conversationId) {
  return request(`/api/v1/conversations/${encodeURIComponent(conversationId)}`);
}

export function replyToPlanning(conversationId, message, csrf) {
  return request(`/api/v1/conversations/${encodeURIComponent(conversationId)}/reply`, {
    method: "POST",
    headers: csrf ? { "X-Agentos-Csrf": csrf } : {},
    body: JSON.stringify({ message: String(message), actor: "brian" }),
  });
}

export function retryPlanningJob(jobId, csrf) {
  return request(`/api/v1/jobs/${encodeURIComponent(jobId)}/retry`, {
    method: "POST",
    headers: csrf ? { "X-Agentos-Csrf": csrf } : {},
    body: JSON.stringify({}),
  });
}

export function startBuild(missionId, csrf) {
  return request(`/api/v1/missions/${encodeURIComponent(missionId)}/run`, {
    method: "POST",
    headers: csrf ? { "X-Agentos-Csrf": csrf } : {},
    body: JSON.stringify({}),
  });
}

const BUILD_RETRY_ROUTES = {
  retry_run: "retry-run",
  retry_pipeline: "retry-pipeline",
  retry_delivery: "retry-delivery",
};

export function retryBuild(missionId, action, csrf) {
  const route = Object.hasOwn(BUILD_RETRY_ROUTES, action)
    ? BUILD_RETRY_ROUTES[action]
    : null;
  if (!route) {
    return Promise.reject(new WorkAPIError("This Build recovery action is unavailable."));
  }
  return request(`/api/v1/missions/${encodeURIComponent(missionId)}/${route}`, {
    method: "POST",
    headers: csrf ? { "X-Agentos-Csrf": csrf } : {},
    body: JSON.stringify({}),
  });
}

export function handleWork(workId, csrf, revisionDigest) {
  return request(`/api/v1/work/${encodeURIComponent(workId)}/handle`, {
    method: "POST",
    headers: csrf ? { "X-Agentos-Csrf": csrf } : {},
    body: JSON.stringify({ revision_digest: revisionDigest }),
  });
}

export function answerDecision(decisionId, choice, csrf) {
  return request(`/api/v1/decisions/${encodeURIComponent(decisionId)}/answer`, {
    method: "POST",
    headers: csrf ? { "X-Agentos-Csrf": csrf } : {},
    body: JSON.stringify({ choice }),
  });
}

export function listKnowledge({ limit } = {}) {
  const query = new URLSearchParams();
  if (limit != null) query.set("limit", String(limit));
  const suffix = query.size ? `?${query}` : "";
  return request(`/api/v1/library/knowledge${suffix}`);
}

export function listVisualVersions(workId) {
  return request(
    `/api/v1/work/${encodeURIComponent(workId)}/visual-versions`,
  );
}

export function captureVisualVersion(workId, version, csrf) {
  return request(
    `/api/v1/work/${encodeURIComponent(workId)}/visual-versions`,
    {
      method: "POST",
      headers: csrf ? { "X-Agentos-Csrf": csrf } : {},
      body: JSON.stringify(version),
    },
  );
}

export function markVisualVersionKnownGood(workId, versionId, csrf) {
  return request(
    `/api/v1/work/${encodeURIComponent(workId)}/visual-versions/${encodeURIComponent(versionId)}/known-good`,
    {
      method: "POST",
      headers: csrf ? { "X-Agentos-Csrf": csrf } : {},
      body: JSON.stringify({}),
    },
  );
}

export function restoreVisualVersion(
  workId, versionId, restoreToken, csrf,
) {
  return request(
    `/api/v1/work/${encodeURIComponent(workId)}/visual-versions/${encodeURIComponent(versionId)}/restore`,
    {
      method: "POST",
      headers: csrf ? { "X-Agentos-Csrf": csrf } : {},
      body: JSON.stringify({ restore_token: restoreToken }),
    },
  );
}
