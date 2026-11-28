/* API client. Credentials are never stored in this file - the session is an
 * HTTP-only cookie set by the server after login. */
const BASE = "";

async function request(path, { method = "GET", body = null, timeoutMs = 20000, headers = {} } = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const resp = await fetch(BASE + path, {
      method,
      headers: body ? { "Content-Type": "application/json", ...headers } : { ...headers },
      body: body ? JSON.stringify(body) : null,
      credentials: "same-origin",
      signal: controller.signal,
    });
    const text = await resp.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch { data = { raw: text }; }
    if (!resp.ok) {
      const detail = (data && (data.detail || data.error)) || `HTTP ${resp.status}`;
      const err = new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
      err.status = resp.status;
      err.data = data;
      throw err;
    }
    return data;
  } finally {
    clearTimeout(timer);
  }
}

/* Named `api` (not `API`) on purpose: app.js declares a global `const API`.
 * Both files are classic scripts sharing one global scope, so a second `const
 * API` here would make app.js throw a SyntaxError and never run. */
const api = {
  request,
  login: (token) => request("/api/auth/login", { method: "POST", body: { token } }),
  logout: () => request("/api/auth/logout", { method: "POST" }),
  session: () => request("/api/auth/session"),
  health: () => request("/api/health"),
  healthDeep: () => request("/api/health/deep", { timeoutMs: 60000 }),
  watchdog: () => request("/api/watchdog"),
  watchdogRun: () => request("/api/watchdog/run", { method: "POST", timeoutMs: 120000 }),

  projects: () => request("/api/projects"),
  createProject: (name, objective = "") => request("/api/projects", { method: "POST", body: { name, objective } }),
  project: (id) => request(`/api/projects/${id}`),
  updateProject: (id, patch) => request(`/api/projects/${id}`, { method: "PATCH", body: patch }),
  files: (id) => request(`/api/projects/${id}/files`),
  fileContent: (id, path) => fetch(`/api/projects/${id}/files/${path}`, { credentials: "same-origin" }).then((r) => r.text()),

  submitCommand: (payload) => request("/api/commands", { method: "POST", body: payload }),
  previewCommand: (payload) => request("/api/commands/preview", { method: "POST", body: payload, timeoutMs: 45000 }),
  tasks: (params = "") => request(`/api/tasks${params}`),
  task: (id) => request(`/api/tasks/${id}`),
  approvals: () => request("/api/approvals"),
  pause: (id, reason = "") => request(`/api/tasks/${id}/pause`, { method: "POST", body: { reason } }),
  resume: (id) => request(`/api/tasks/${id}/resume`, { method: "POST" }),
  cancel: (id, reason = "") => request(`/api/tasks/${id}/cancel`, { method: "POST", body: { reason } }),
  retry: (id) => request(`/api/tasks/${id}/retry`, { method: "POST" }),
  approve: (id, reason = "") => request(`/api/tasks/${id}/approve`, { method: "POST", body: { reason } }),
  reject: (id, reason = "") => request(`/api/tasks/${id}/reject`, { method: "POST", body: { reason } }),

  events: (params = "") => request(`/api/events${params}`),
  humanActions: (params = "") => request(`/api/human-actions${params}`),
  updateHumanAction: (id, patch) => request(`/api/human-actions/${id}`, { method: "PATCH", body: patch }),
  findings: (pid) => request(`/api/projects/${pid}/findings`),

  syncPull: (cursor, limit = 500) => request(`/api/sync/pull?cursor=${cursor}&limit=${limit}`),
  syncAck: (ids) => request("/api/sync/ack", { method: "POST", body: { ids } }),
  syncPush: (items) => request("/api/sync/push", { method: "POST", body: { items } }),

  settings: () => request("/api/settings"),
  updateSettings: (patch) => request("/api/settings", { method: "PATCH", body: patch }),
  updateSecrets: (patch) => request("/api/settings/secrets", { method: "POST", body: patch }),

  credentials: () => request("/api/credentials"),
  projectCredentials: (pid) => request(`/api/projects/${pid}/credentials`),
  setCredential: (key, value, scope, projectId) =>
    request("/api/credentials", { method: "POST", body: { key, value, scope },
      headers: projectId ? { "X-Project-Id": projectId } : {} }),
  deleteCredential: (key, scope, projectId) =>
    request(`/api/credentials/${encodeURIComponent(key)}?scope=${scope}`,
      { method: "DELETE", headers: projectId ? { "X-Project-Id": projectId } : {} }),
  credentialSlots: () => request("/api/credential-slots"),
  createCredentialSlot: (body) =>
    request("/api/credential-slots", { method: "POST", body }),
  deleteCredentialSlot: (key) =>
    request(`/api/credential-slots/${encodeURIComponent(key)}`, { method: "DELETE" }),
  tools: () => request("/api/tools"),
  connectors: () => request("/api/connectors"),
  selfImprovement: () => request("/api/self-improvement"),
  runScout: () => request("/api/self-improvement/scout", { method: "POST", timeoutMs: 120000 }),
  approveTool: (payload) => request("/api/self-improvement/approve", { method: "POST", body: payload }),
  payments: () => request("/api/payments"),
  paymentsSetup: (payload) => request("/api/payments/setup", { method: "POST", body: payload }),
  paymentsChange: (payload) => request("/api/payments/change", { method: "POST", body: payload }),
  paymentsVerify: (payload) => request("/api/payments/verify", { method: "POST", body: payload }),
  probeModel: (payload) => request("/api/tools/probe-model", { method: "POST", body: payload, timeoutMs: 90000 }),
  workerPause: () => request("/api/worker/pause", { method: "POST" }),
  workerResume: () => request("/api/worker/resume", { method: "POST" }),
  exportServer: () => request("/api/export", { timeoutMs: 60000 }),
};

window.OperatorAPI = api;
