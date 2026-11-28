/* AI Business Operator - mobile-first PWA front end.
 *
 * Screens: Command centre, Project workspace, Activity ledger, Human-action
 * queue, Settings, Task controls. All records are written to IndexedDB as they
 * arrive and are readable offline.
 */
const DB = window.OperatorDB;
const API = window.OperatorAPI;

const state = {
  authed: false,
  online: navigator.onLine,
  projects: [],
  activeProjectId: null,
  cursor: 0,
  syncTimer: null,
  view: "command",
};

/* ---------------- helpers ---------------- */
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

function esc(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}
function fmtTime(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  return d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}
function fmtBytes(n) {
  if (!n) return "0 B";
  const u = ["B", "KB", "MB", "GB"];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(i ? 1 : 0)} ${u[i]}`;
}
function toast(msg, kind = "info", ms = 3200) {
  const el = $("#toast");
  el.textContent = msg;
  el.className = `toast show ${kind}`;
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.className = "toast"; }, ms);
}
function badge(text, cls = "") { return `<span class="badge ${cls}">${esc(text)}</span>`; }

/* Render the credentials catalog for one scope.
 *
 * `projectId` of null means the account-wide page. Values are write-only: the
 * server sends back only whether a credential is set and a masked hint, so this
 * never has a secret to display or leak.
 */
async function renderCredentials(root, projectId) {
  if (!root) return;
  let data = null;
  try {
    data = projectId ? await API.projectCredentials(projectId) : await API.credentials();
  } catch (e) {
    root.innerHTML = `<p class="muted">Could not load credentials: ${esc(e.message)}</p>`;
    return;
  }
  const where = projectId ? "this project" : "every project";

  const groupHtml = data.groups.map((g) => `
    <div class="card">
      <h3>${esc(g.group)}</h3>
      ${g.items.map((it) => credRow(it, projectId)).join("")}
    </div>`).join("");

  root.innerHTML = `
    <div class="card">
      <h3>Credentials for ${esc(where)}</h3>
      <p class="small muted">Set a key here and the agent uses it for
        ${projectId ? "this project only. Another project keeps its own." : "every project."}
        Values are encrypted on the server and are never shown again after saving —
        you will only see whether one is set. A project value overrides an
        account-wide one.</p>
      <p class="small muted">Free tiers are marked. Nothing here costs money unless you
        choose a paid key yourself.</p>
      ${data.missing_required && data.missing_required.length
        ? `<p class="small"><span class="chip warn">needs attention</span>
             Required but not set: ${data.missing_required.map(esc).join(", ")}</p>`
        : ""}
    </div>
    ${groupHtml}
    ${slotFormHtml()}`;

  const newSlotForm = $("#slot-form", root);
  if (newSlotForm) {
    // Expanded only when nothing custom exists yet; otherwise it stays folded so
    // an existing slot list is not pushed off-screen.
    const hasCustom = data.groups.some((g) => g.items.some((it) => it.custom));
    newSlotForm.open = !hasCustom;
  }

  $$("[data-cred-save]", root).forEach((btn) => btn.onclick = async () => {
    const key = btn.dataset.credSave;
    const input = $(`#cred-input-${CSS.escape(key)}`, root);
    const value = (input.value || "").trim();
    if (!value) { toast("Enter a value first.", "warn"); return; }
    btn.disabled = true;
    try {
      await API.setCredential(key, value, projectId ? "project" : "global", projectId);
      input.value = "";
      toast(`${key} saved.`, "ok");
      await renderCredentials(root, projectId);
    } catch (e) {
      toast(`Could not save: ${e.message}`, "err");
    } finally { btn.disabled = false; }
  });

  $$("[data-cred-clear]", root).forEach((btn) => btn.onclick = async () => {
    const key = btn.dataset.credClear;
    const scope = btn.dataset.credScope;
    if (!confirm(`Remove ${key} from ${scope}? The agent will stop using it.`)) return;
    try {
      await API.deleteCredential(key, scope, projectId);
      toast(`${key} removed.`, "ok");
      await renderCredentials(root, projectId);
    } catch (e) { toast(`Could not remove: ${e.message}`, "err"); }
  });

  const createBtn = $("#slot-create", root);
  if (createBtn) createBtn.onclick = async () => {
    const val = (id) => ($(`#${id}`, root)?.value || "").trim();
    const body = {
      key: val("slot-key"),
      label: val("slot-label"),
      help: val("slot-help"),
      url: val("slot-url"),
      group: val("slot-group") || "Custom",
      scope: $("#slot-scope", root)?.value || "project",
      secret: !!$("#slot-secret", root)?.checked,
      placeholder: val("slot-placeholder"),
      required: !!$("#slot-required", root)?.checked,
    };
    if (!body.key || !body.label) {
      toast("A key and a label are required.", "warn");
      return;
    }
    createBtn.disabled = true;
    try {
      await API.createCredentialSlot(body);
      toast(`Slot ${body.key} created.`, "ok");
      await renderCredentials(root, projectId);
    } catch (e) {
      toast(`Could not create slot: ${e.message}`, "err");
    } finally { createBtn.disabled = false; }
  };

  $$("[data-slot-del]", root).forEach((btn) => btn.onclick = async () => {
    const key = btn.dataset.slotDel;
    if (!confirm(`Delete the ${key} slot? Any value stored for it is removed too.`)) return;
    try {
      await API.deleteCredentialSlot(key);
      toast(`Slot ${key} deleted.`, "ok");
      await renderCredentials(root, projectId);
    } catch (e) { toast(`Could not delete slot: ${e.message}`, "err"); }
  });
}

function credRow(it, projectId) {
  const state = it.set
    ? badge(`set · ${it.source}`, it.source === "project" ? "ok" : it.source === "global" ? "" : "muted")
    : badge("not set", "muted");
  // A credential inherited from the account can be cleared here only if it was
  // set here; otherwise point at where it actually lives.
  const clearable = it.set && ((projectId && it.source === "project") ||
                               (!projectId && it.source === "global"));
  const free = it.free ? `<span class="chip">free tier</span>` : `<span class="chip warn">paid</span>`;
  const kind = it.secret
    ? `<span class="chip">secret</span>`
    : `<span class="chip">plain text</span>`;
  const custom = it.custom
    ? `<span class="chip ok">custom</span>`
    : "";
  const req = it.required ? `<span class="chip warn">required</span>` : "";
  const getIt = it.url
    ? `<a class="small" href="${esc(it.url)}" target="_blank" rel="noopener noreferrer">Get one here ↗</a>`
    : "";
  // Plain-text keys keep their value visible: masking a model name or a port
  // number only makes the screen harder to read without protecting anything.
  const inputType = it.secret ? "password" : "text";
  return `
    <div class="cred-row" data-key="${esc(it.key)}">
      <div class="row gap wrap">
        <span class="grow"><strong>${esc(it.label)}</strong>
          <span class="muted small">· ${esc(it.key)}</span></span>
        ${custom}${req}${kind}${free} ${state}
      </div>
      <div class="small muted">${esc(it.help)}</div>
      <div class="small muted">
        ${getIt}
        ${it.hint ? ` · current: <code>${esc(it.hint)}</code>` : ""}
        ${it.unlocks && it.unlocks.length ? ` · enables: ${it.unlocks.map(esc).join(", ")}` : ""}
      </div>
      <div class="row gap wrap">
        <input id="cred-input-${esc(it.key)}" type="${inputType}" autocomplete="off"
          placeholder="${esc(it.placeholder || (it.secret ? "Paste value to set" : "Enter value"))}"
          class="grow">
        <button class="btn tiny primary" data-cred-save="${esc(it.key)}">Save</button>
        ${clearable ? `<button class="btn tiny" data-cred-clear="${esc(it.key)}"
          data-cred-scope="${esc(it.source)}">Remove</button>` : ""}
        ${it.custom ? `<button class="btn tiny" data-slot-del="${esc(it.key)}"
          data-slot-scope="${esc(it.scope)}"
          title="Delete this slot and any value stored for it">Delete slot</button>` : ""}
      </div>
    </div>`;
}

/* The form that declares a new slot. It asks for the same descriptive fields the
 * built-in catalog carries, so an operator-defined slot is not a bare text box. */
function slotFormHtml() {
  return `
  <details class="card" id="slot-form">
    <summary><strong>Add a credential slot</strong>
      <span class="small muted">— for a service this list does not cover</span></summary>
    <p class="small muted">Declare the slot once here and it appears in Settings
      above with the same description, link and masking as the built-in ones.
      Use this for a niche API, a second mailbox, or any key the agent asks you
      for that is not already listed.</p>
    <div class="grid2">
      <label>Key <span class="muted small">(A-Z, 0-9, underscore)</span>
        <input id="slot-key" placeholder="SHOPIFY_ADMIN_TOKEN" autocomplete="off"></label>
      <label>Label
        <input id="slot-label" placeholder="Shopify admin token" autocomplete="off"></label>
      <label>Group <span class="muted small">(heading in Settings)</span>
        <input id="slot-group" placeholder="Custom" value="Custom" autocomplete="off"></label>
      <label>Scope
        <select id="slot-scope">
          <option value="project">Per project — a different value per project</option>
          <option value="global">Account-wide — one value for everything</option>
        </select></label>
    </div>
    <label>What it is for
      <input id="slot-help" placeholder="Pushes products to the Shopify store."
        autocomplete="off"></label>
    <label>Where to get it <span class="muted small">(optional link)</span>
      <input id="slot-url" placeholder="https://admin.shopify.com/settings/apps"
        autocomplete="off"></label>
    <label>Example value <span class="muted small">(placeholder hint)</span>
      <input id="slot-placeholder" placeholder="shpat_…" autocomplete="off"></label>
    <div class="row gap wrap">
      <label class="row gap"><input type="checkbox" id="slot-secret" checked>
        <span>This value is a secret (mask it)</span></label>
      <label class="row gap"><input type="checkbox" id="slot-required">
        <span>Required — flag it when unset</span></label>
    </div>
    <div class="row gap">
      <button class="btn primary" id="slot-create">Create slot</button>
    </div>
  </details>`;
}

/* ---------------- boot ---------------- */
document.addEventListener("DOMContentLoaded", async () => {
  await DB.openDb();
  bindGlobal();
  updateOnlineStatus();
  window.addEventListener("online", onOnline);
  window.addEventListener("offline", onOnline);

  try {
    const s = await retrySession();
    if (s.authenticated) {
      await enterApp();
    } else {
      showLogin(s.configured);
    }
  } catch (e) {
    // Backend unreachable after retries: allow offline reading of local records.
    showOfflineMode(e);
  }
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/service-worker.js").catch(() => {});
    // When a new worker takes control, reload once so the user is not left on a
    // stale shell. Guarded by a flag to avoid a reload loop.
    let reloaded = false;
    navigator.serviceWorker.addEventListener("controllerchange", () => {
      if (reloaded) return;
      reloaded = true;
      location.reload();
    });
  }
});

function bindGlobal() {
  $("#login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const token = $("#token-input").value.trim();
    if (!token) return;
    try {
      await API.login(token);
      $("#token-input").value = "";
      await enterApp();
    } catch (err) {
      $("#login-error").textContent = err.message || "Login failed";
    }
  });
  $$(".nav-btn").forEach((btn) => btn.addEventListener("click", () => switchView(btn.dataset.view)));
  $$("[data-goto]").forEach((el) => el.addEventListener("click", () => switchView(el.dataset.goto)));
  const bind = (sel, handler) => { const el = $(sel); if (el) el.addEventListener("click", handler); };
  bind("#logout-btn", async () => {
    try { await API.logout(); } catch {}
    location.reload();
  });
  bind("#sync-now", () => syncNow(true));
  bind("#global-pause", toggleGlobalPause);
  const retryBtn = $("#retry-connection");
  if (retryBtn) retryBtn.addEventListener("click", retryConnection);
}

// Re-check the backend on demand from the offline banner.
async function retryConnection() {
  try {
    const s = await retrySession(2);
    if (s.authenticated) {
      await enterApp();
      toast("Back online", "ok");
    } else {
      clearOfflineMode();
      showLogin(s.configured);
    }
  } catch {
    toast("Still unreachable", "warn");
  }
}

function updateOnlineStatus() {
  const el = $("#net-status");
  if (!el) return;
  state.online = navigator.onLine;
  el.className = `net ${state.online ? "online" : "offline"}`;
  el.textContent = state.online ? "Online" : "Offline";
  $("#offline-banner").style.display = state.online ? "none" : "block";
}

// The backend can be briefly unreachable at boot (cold start, container restart).
// A single failure is not proof the app is offline, so retry with a short backoff
// before falling back to offline read-only mode.
async function retrySession(attempts = 4) {
  let lastErr;
  for (let i = 0; i < attempts; i++) {
    try {
      return await API.session();
    } catch (e) {
      lastErr = e;
      await new Promise((r) => setTimeout(r, 600 * (i + 1)));
    }
  }
  throw lastErr;
}

function clearOfflineMode() {
  const banner = $("#offline-banner");
  if (banner) banner.style.display = "none";
  const t = $("#offline-text");
  if (t) t.textContent = "Offline: showing saved records only.";
  updateOnlineStatus();
}

function onOnline() {
  updateOnlineStatus();
  if (state.online && state.authed) {
    toast("Back online - syncing", "ok");
    syncNow(true);
    flushOutbox();
  }
}

function showLogin(configured) {
  $("#login-screen").style.display = "flex";
  $("#app").style.display = "none";
  if (!configured) {
    $("#login-error").textContent =
      "The server has no OPERATOR_TOKEN set. Set it in the environment and restart.";
  }
}

function showOfflineMode(err) {
  $("#login-screen").style.display = "none";
  $("#app").style.display = "flex";
  $("#app").style.flexDirection = "column";
  state.authed = false;
  $("#offline-banner").style.display = "block";
  const t = $("#offline-text");
  if (t) {
    t.textContent =
      "Offline: showing saved records only. The backend is unreachable, so tasks cannot run.";
  }
  renderAll();
  toast("Backend unreachable - offline read-only mode", "warn", 5000);
}

async function enterApp() {
  state.authed = true;
  clearOfflineMode();
  $("#login-screen").style.display = "none";
  $("#app").style.display = "flex";
  $("#app").style.flexDirection = "column";
  await syncNow(false);
  await refreshHealth();
  await loadProjects();
  await renderAll();
  if (state.syncTimer) clearInterval(state.syncTimer);
  state.syncTimer = setInterval(() => { if (state.online) syncNow(false); }, 8000);
  flushOutbox();
}

/* ---------------- sync ---------------- */
async function syncNow(showToast) {
  if (!state.online || !state.authed) return;
  try {
    const cursor = await DB.getMeta("cursor", 0);
    let total = 0, guard = 0;
    let c = cursor;
    while (guard++ < 20) {
      const res = await API.syncPull(c, 500);
      if (!res.items || !res.items.length) break;
      total += await applySyncItems(res.items);
      c = res.cursor;
      await DB.setMeta("cursor", c);
      await API.syncAck(res.items.map((i) => i.sync_id));
      if (res.items.length < 500) break;
    }
    await DB.setMeta("last_sync", Date.now());
    if (total && showToast) toast(`Synced ${total} records`, "ok");
    if (total) await renderAll();
    await updateStorageIndicator();
  } catch (e) {
    if (showToast) toast("Sync failed: " + e.message, "err");
  }
}

async function applySyncItems(items) {
  let n = 0;
  for (const item of items) {
    const p = item.payload || {};
    try {
      switch (item.kind) {
        case "event": await DB.put("events", normalizeEvent(p)); n++; break;
        case "finding": await DB.put("findings", p); n++; break;
        case "human_action": await DB.put("human_actions", p); n++; break;
        default: break;
      }
    } catch (e) { /* keep syncing other records */ }
  }
  // After applying events, refresh the tasks/projects/steps they belong to.
  const projectIds = new Set();
  const taskIds = new Set();
  for (const item of items) {
    const p = item.payload || {};
    if (p.project_id) projectIds.add(p.project_id);
    if (p.task_id) taskIds.add(p.task_id);
  }
  if (projectIds.size) await refreshProjects([...projectIds]);
  for (const tid of taskIds) {
    try { await refreshTask(tid); } catch {}
  }
  return n;
}

function normalizeEvent(p) {
  return { ...p, id: p.id, created_at: p.created_at };
}

async function refreshProjects(ids) {
  for (const pid of ids) {
    try {
      const data = await API.project(pid);
      await DB.put("projects", data.project);
      await DB.putMany("findings", data.findings || []);
      await DB.putMany("human_actions", data.human_actions || []);
    } catch {}
  }
  await loadProjects();
}

async function refreshTask(tid) {
  const data = await API.task(tid);
  await DB.put("tasks", data.task);
  await DB.putMany("steps", data.steps || []);
  await DB.putMany("events", (data.events || []).map(normalizeEvent));
  if (data.task && data.task.project_id) {
    try {
      const p = await API.project(data.task.project_id);
      await DB.put("projects", p.project);
      await DB.putMany("human_actions", p.human_actions || []);
      await DB.putMany("findings", p.findings || []);
    } catch {}
  }
}

async function flushOutbox() {
  if (!state.online || !state.authed) return;
  const queued = await DB.listOutbox();
  for (const item of queued) {
    try {
      const res = await API.submitCommand({
        command: item.command, project_id: item.project_id || null,
        project_name: item.project_name || null, kind: item.kind || "general",
        priority: item.priority || 5, client_task_id: item.client_task_id,
      });
      await DB.put("tasks", res.task);
      await DB.removeOutbox(item.id);
      toast("Queued command submitted", "ok");
    } catch (e) { break; }
  }
}

/* ---------------- data loading ---------------- */
async function loadProjects() {
  try {
    const { projects } = await API.projects();
    state.projects = projects;
    await DB.putMany("projects", projects);
  } catch {
    state.projects = await DB.all("projects");
  }
}

async function refreshHealth() {
  const pill = $("#sync-status");
  try {
    const h = await API.health();
    if (pill) {
      pill.textContent = h.worker.global_paused ? "worker paused" : "synced";
      pill.className = `sync-pill ${h.worker.global_paused ? "warn" : "ok"}`;
    }
    const btn = $("#global-pause");
    if (btn) {
      btn.textContent = h.worker.global_paused ? "Resume worker" : "Pause worker";
      btn.dataset.paused = h.worker.global_paused ? "1" : "0";
    }
  } catch {
    if (pill) { pill.textContent = "offline"; pill.className = "sync-pill warn"; }
  }
}

async function updateStorageIndicator() {
  const est = await DB.storageEstimate();
  const el = $("#storage-indicator");
  if (el) el.textContent = est.quota ? `${fmtBytes(est.usage)} / ${fmtBytes(est.quota)}` : "n/a";
}

async function toggleGlobalPause() {
  const paused = $("#global-pause").dataset.paused === "1";
  try {
    if (paused) await API.workerResume(); else await API.workerPause();
    await refreshHealth();
    toast(paused ? "Worker resumed" : "Worker paused", "ok");
  } catch (e) { toast("Failed: " + e.message, "err"); }
}

/* ---------------- views ---------------- */
function switchView(view) {
  state.view = view;
  $$(".nav-btn").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
  $$(".view").forEach((v) => v.style.display = v.id === `view-${view}` ? "block" : "none");
  renderAll();
}

async function renderAll() {
  await renderCommandCenter();
  await renderWorkspace();
  await renderLedger();
  await renderActions();
  await renderSettings();
  await updateStorageIndicator();
}

/* ---- Command centre ---- */
async function renderCommandCenter() {
  const projects = await DB.all("projects");
  const sel = $("#project-select");
  const current = sel.value;
  sel.innerHTML = `<option value="">+ New project from this command</option>` +
    projects.map((p) => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join("");
  if (current) sel.value = current;

  const tasks = await DB.all("tasks");
  tasks.sort((a, b) => b.created_at - a.created_at);
  const recent = tasks.slice(0, 12);
  $("#recent-tasks").innerHTML = recent.length ? recent.map(taskRow).join("") :
    `<p class="muted">No work yet. Describe what you want in the box above.</p>`;

  // Summary tiles: at-a-glance status without navigating menus.
  const running = tasks.filter((t) =>
    ["queued", "planning", "running"].includes(t.state)).length;
  const actions = await DB.all("human_actions");
  const needing = actions.filter((a) => a.status === "open" || a.status === "in_progress").length;
  const activeProjects = projects.filter((p) => (p.status || "") !== "archived");
  const setNum = (id, v) => { const el = $(`#${id}`); if (el) el.textContent = v; };
  setNum("tile-running", running);
  setNum("tile-needing", needing);
  setNum("tile-projects", activeProjects.length);

  const ap = $("#active-projects");
  if (ap) {
    const sorted = activeProjects.sort((a, b) => (b.updated_at || 0) - (a.updated_at || 0));
    ap.innerHTML = sorted.length ? sorted.map((p) => {
      const pt = tasks.filter((t) => t.project_id === p.id);
      const done = pt.filter((t) => t.state === "completed").length;
      const pct = pt.length ? Math.round((done / pt.length) * 100) : 0;
      return `<div class="proj-line" data-goto-project="${esc(p.id)}">
        <div class="grow">
          <div class="proj-name">${esc(p.name)}</div>
          <div class="small muted">${pt.length} task${pt.length === 1 ? "" : "s"} · ${done} done</div>
          <div class="progressbar"><span style="width:${pct}%"></span></div>
        </div>
        ${badge(p.status || "active", "")}
      </div>`;
    }).join("") : `<p class="muted small">No projects yet. Submit a command to create one.</p>`;
    $$("[data-goto-project]").forEach((el) => el.onclick = () => {
      state.activeProjectId = el.dataset.gotoProject;
      switchView("workspace");
    });
  }

  bindTaskButtons();
}

function taskRow(t) {
  const stateCls = {
    completed: "ok", failed: "err", cancelled: "muted", running: "run",
    planning: "run", queued: "wait", waiting_approval: "warn",
    waiting_external: "warn", paused: "warn",
  }[t.state] || "";
  return `
    <div class="card task" data-task="${esc(t.id)}">
      <div class="row">
        <div class="grow">
          <div class="cmd">${esc((t.command || "").slice(0, 140))}</div>
          <div class="muted small">${fmtTime(t.created_at)} · ${esc(t.kind || "general")}</div>
        </div>
        ${badge(t.state, stateCls)}
      </div>
      ${t.result_summary ? `<div class="small muted">${esc(t.result_summary)}</div>` : ""}
      ${t.error ? `<div class="small err-text">${esc(t.error)}</div>` : ""}
      <div class="row gap wrap">
        <button class="btn tiny" data-open="${esc(t.id)}">Open</button>
        <button class="btn tiny" data-pause="${esc(t.id)}">Pause</button>
        <button class="btn tiny" data-resume="${esc(t.id)}">Resume</button>
        <button class="btn tiny danger" data-cancel="${esc(t.id)}">Cancel</button>
        <button class="btn tiny" data-retry="${esc(t.id)}">Retry</button>
        ${t.state === "waiting_approval" ? `<button class="btn tiny primary" data-approve="${esc(t.id)}">Approve</button>
        <button class="btn tiny danger" data-reject="${esc(t.id)}">Reject</button>` : ""}
      </div>
    </div>`;
}

function bindTaskButtons() {
  $$("[data-open]").forEach((b) => b.onclick = () => openTask(b.dataset.open));
  $$("[data-pause]").forEach((b) => b.onclick = () => taskAction(b.dataset.pause, "pause"));
  $$("[data-resume]").forEach((b) => b.onclick = () => taskAction(b.dataset.resume, "resume"));
  $$("[data-cancel]").forEach((b) => b.onclick = () => taskAction(b.dataset.cancel, "cancel"));
  $$("[data-retry]").forEach((b) => b.onclick = () => taskAction(b.dataset.retry, "retry"));
  $$("[data-approve]").forEach((b) => b.onclick = () => taskAction(b.dataset.approve, "approve"));
  $$("[data-reject]").forEach((b) => b.onclick = () => taskAction(b.dataset.reject, "reject"));
  $$("[data-project]").forEach((b) => b.onclick = () => { state.activeProjectId = b.dataset.project; switchView("workspace"); });
}

async function taskAction(tid, action) {
  if (!state.online || !state.authed) { toast("Offline: cannot control tasks", "warn"); return; }
  try {
    if (action === "pause") await API.pause(tid);
    else if (action === "resume") await API.resume(tid);
    else if (action === "cancel") await API.cancel(tid, "cancelled from phone");
    else if (action === "retry") await API.retry(tid);
    else if (action === "approve") await API.approve(tid, "approved from phone");
    else if (action === "reject") await API.reject(tid, "rejected from phone");
    await refreshTask(tid);
    await syncNow(false);
    await renderAll();
    toast(`Task ${action}d`, "ok");
  } catch (e) { toast(`${action} failed: ${e.message}`, "err"); }
}

async function openTask(tid) {
  const t = await DB.get("tasks", tid);
  if (t && t.project_id) state.activeProjectId = t.project_id;
  switchView("workspace");
  setTimeout(() => {
    const el = $(`[data-task-detail="${tid}"]`);
    if (el) el.scrollIntoView({ behavior: "smooth", block: "center" });
  }, 120);
}

/* ---- Project workspace ---- */
async function renderWorkspace() {
  const projects = await DB.all("projects");
  projects.sort((a, b) => b.updated_at - a.updated_at);
  const picker = $("#ws-project-select");
  picker.innerHTML = projects.map((p) =>
    `<option value="${esc(p.id)}" ${p.id === state.activeProjectId ? "selected" : ""}>${esc(p.name)}</option>`).join("");
  if (!state.activeProjectId && projects.length) state.activeProjectId = projects[0].id;
  picker.onchange = () => { state.activeProjectId = picker.value; renderWorkspace(); };

  const root = $("#workspace-body");
  if (!state.activeProjectId) {
    root.innerHTML = `<p class="muted">No projects yet. Submit a command in the Command centre.</p>`;
    return;
  }
  const pid = state.activeProjectId;
  const project = await DB.get("projects", pid);
  const tasks = (await DB.allByIndex("tasks", "project_id", pid)).sort((a, b) => b.created_at - a.created_at);
  const findings = await DB.allByIndex("findings", "project_id", pid);
  const actions = await DB.allByIndex("human_actions", "project_id", pid);

  let html = `<div class="card">
    <h2>${esc(project ? project.name : "Project")}</h2>
    <p class="muted">${esc(project ? project.objective : "")}</p>
    ${badge(project ? project.status : "", "")}
  </div>`;

  for (const t of tasks) {
    const steps = (await DB.allByIndex("steps", "task_id", t.id)).sort((a, b) => a.idx - b.idx);
    const done = steps.filter((s) => s.status === "done").length;
    const selfStarted = t.origin === "continuation";
    html += `<div class="card" data-task-detail="${esc(t.id)}">
      <div class="row"><div class="grow"><strong>${esc((t.command || "").slice(0, 120))}</strong></div>
      ${badge(t.state, t.state === "completed" ? "ok" : t.state === "failed" ? "err" : "")}</div>
      <div class="small muted">${done}/${steps.length} steps · ${fmtTime(t.created_at)}
        ${selfStarted ? `<span class="chip">agent-started</span>` : ""}</div>
      <div class="plan">${steps.map(stepRow).join("")}</div>
      <div class="row gap wrap">
        <button class="btn tiny" data-reports="${esc(t.id)}">Reports &amp; files</button>
        <button class="btn tiny" data-open="${esc(t.id)}">Ledger</button>
      </div>
    </div>`;
  }

  html += `<div class="card"><h3>Findings &amp; sources (${findings.length})</h3>`;
  html += findings.length ? findings.slice(0, 40).map((f) => `
    <div class="finding">
      <div><a href="${esc(f.url)}" target="_blank" rel="noopener">${esc(f.title || f.url)}</a></div>
      <div class="small muted">${esc(f.publisher || "")} ${f.published_at ? "· " + esc(f.published_at) : ""}
        · retrieved ${esc(f.retrieved_at || "")} ${badge(f.confidence, "wait")} ${badge(f.kind, "")}</div>
      ${f.claim ? `<div class="small">${esc(f.claim)}</div>` : ""}
      ${f.limitations ? `<div class="small muted">Limitation: ${esc(f.limitations)}</div>` : ""}
    </div>`).join("") : `<p class="muted small">None yet.</p>`;
  html += `</div>`;

  html += `<div class="card"><h3>Human actions for this project (${actions.length})</h3>` +
    (actions.length ? actions.map(actionRow).join("") : `<p class="muted small">None.</p>`) + `</div>`;

  html += `<div class="card">
    <div class="row gap wrap">
      <h3 class="grow">This project's accounts &amp; keys</h3>
      <button class="btn tiny" id="toggle-project-creds">Show</button>
    </div>
    <p class="small muted">Email accounts, publishing tokens and shop logins the agent
      should use for <strong>${esc(project ? project.name : "this project")}</strong>.
      Keep them here so a different project never uses them by accident.</p>
    <div id="project-creds" style="display:none"></div>
  </div>`;

  root.innerHTML = html;
  bindTaskButtons();
  $$("[data-reports]").forEach((b) => b.onclick = () => showFiles(pid, b.dataset.reports));
  const credToggle = $("#toggle-project-creds");
  if (credToggle) {
    credToggle.onclick = async () => {
      const box = $("#project-creds");
      const showing = box.style.display !== "none";
      box.style.display = showing ? "none" : "block";
      credToggle.textContent = showing ? "Show" : "Hide";
      if (!showing) await renderCredentials(box, pid);
    };
  }
}

function stepRow(s) {
  const cls = { done: "ok", failed: "err", running: "run", retrying: "warn",
                blocked: "warn", pending: "", skipped: "muted" }[s.status] || "";
  const awaiting = s.approval_status === "required";
  const rejected = s.approval_status === "rejected";
  const granted = s.approval_status === "granted";
  const blocked = s.status === "blocked";
  const extra = awaiting ? `<span class="chip">awaiting approval</span>`
    : blocked ? `<span class="chip">waiting on you</span>`
    : granted ? `<span class="chip">approved</span>`
    : rejected ? `<span class="chip">rejected</span>` : "";
  return `<div class="step ${cls} ${awaiting ? "awaiting" : ""}">
    <span class="dot ${awaiting ? "warn" : cls}"></span>
    <span class="grow">${esc(s.title)} <span class="muted small">[${esc(s.tool)}]</span>${extra}</span>
    ${badge(s.status, cls)}
  </div>`;
}

async function showFiles(pid, tid) {
  try {
    const { files } = await API.files(pid);
    const el = $("#file-modal");
    el.innerHTML = `<div class="modal-inner">
      <h3>Generated files</h3>
      ${files.length ? files.map((f) => `<button class="btn tiny" data-file="${esc(f.path)}">${esc(f.path)} (${fmtBytes(f.bytes)})</button>`).join("<br>") : "<p class='muted'>None yet.</p>"}
      <pre id="file-preview" class="preview"></pre>
      <button class="btn" id="close-modal">Close</button>
    </div>`;
    el.style.display = "flex";
    $("#close-modal").onclick = () => { el.style.display = "none"; };
    $$("[data-file]", el).forEach((b) => b.onclick = async () => {
      const text = await API.fileContent(pid, b.dataset.file);
      $("#file-preview").textContent = text.slice(0, 20000);
    });
  } catch (e) { toast("Could not list files: " + e.message, "err"); }
}

/* ---- Activity ledger ---- */
async function renderLedger() {
  const events = await DB.all("events");
  events.sort((a, b) => (b.created_at || 0) - (a.created_at || 0));
  const filter = $("#ledger-filter").value.trim().toLowerCase();
  const level = $("#ledger-level").value;
  let rows = events;
  if (filter) rows = rows.filter((e) =>
    JSON.stringify(e).toLowerCase().includes(filter));
  if (level) rows = rows.filter((e) => e.level === level);
  const shown = rows.slice(0, 300);
  $("#ledger-body").innerHTML = shown.length ? shown.map(eventRow).join("") :
    `<p class="muted">No matching events.</p>`;
}

function eventRow(e) {
  const cls = { error: "err", warning: "warn" }[e.level] || "";
  return `<div class="card event ${cls}">
    <div class="row">
      <div class="grow"><strong>${esc(e.kind)}</strong>
        ${e.tool ? `<span class="chip">${esc(e.tool)}</span>` : ""}
        ${e.provider ? `<span class="chip">${esc(e.provider)}</span>` : ""}
        ${e.verification && e.verification !== "none" ? badge(e.verification, e.verification === "verified" ? "ok" : "wait") : ""}
        ${e.approval && e.approval !== "n/a" ? badge("approval:" + e.approval, e.approval === "required" ? "warn" : "") : ""}
      </div>
      <span class="muted small">${fmtTime(e.created_at)}</span>
    </div>
    <div>${esc(e.summary || "")}</div>
    ${e.error ? `<div class="small err-text">${esc(e.error)}</div>` : ""}
    ${e.retry ? `<div class="small muted">retry #${esc(e.retry)}</div>` : ""}
    ${e.files && e.files.length ? `<div class="small muted">files: ${e.files.map((f) => esc(f.path)).join(", ")}</div>` : ""}
    ${e.usage ? `<div class="small muted">tokens: ${esc(JSON.stringify(e.usage))}</div>` : ""}
    ${e.data ? `<details><summary class="small muted">details</summary><pre class="preview">${esc(JSON.stringify(e.data, null, 1)).slice(0, 3000)}</pre></details>` : ""}
  </div>`;
}

/* ---- Human-action queue ---- */
async function renderActions() {
  await renderApprovals();
  const actions = await DB.all("human_actions");
  actions.sort((a, b) => b.created_at - a.created_at);
  const open = actions.filter((a) => a.status === "open" || a.status === "in_progress");
  $("#actions-summary").textContent = `${open.length} open · ${actions.length} total`;
  $("#actions-body").innerHTML = actions.length ? actions.map(actionRow).join("") :
    `<p class="muted">No actions require your attention yet.</p>`;
  $$("[data-action-status]").forEach((b) => b.onclick = () => updateAction(b.dataset.actionStatus, b.dataset.status));
}

/* ---- Approvals: the consent queue ----
 * These are steps the agent has reached that change something outside the app.
 * They cannot run until you decide, so each one is shown with exactly what it
 * will do, whether it can be undone, and whether anything it needs is missing. */
async function renderApprovals() {
  const root = $("#approvals-body");
  if (!root) return;
  if (!state.online || !state.authed) {
    root.innerHTML = `<p class="muted small">Approvals need a connection: the decision is sent to
      the server, so it is unavailable offline.</p>`;
    return;
  }
  let list = [];
  try { list = (await API.approvals()).approvals || []; }
  catch (e) { root.innerHTML = `<p class="muted small">Could not load approvals: ${esc(e.message)}</p>`; return; }

  if (!list.length) {
    root.innerHTML = `<p class="muted small">Nothing is waiting for approval. Consequential
      actions (publishing, sending, ordering, registering) appear here before they run.</p>`;
    return;
  }
  root.innerHTML = `<div class="section-label">Waiting for your approval (${list.length})</div>` +
    list.map(approvalCard).join("");
  $$("[data-approve-step]").forEach((b) => b.onclick = () => decide(b.dataset.approveStep, "approve"));
  $$("[data-reject-step]").forEach((b) => b.onclick = () => decide(b.dataset.rejectStep, "reject"));
}

function approvalCard(a) {
  const p = a.preview || {};
  const flags = [];
  if (p.irreversible) flags.push(badge("cannot be undone", "err"));
  if (p.spends_money) flags.push(badge("spends money", "warn"));
  if (p.missing_credentials && p.missing_credentials.length)
    flags.push(badge(`needs ${p.missing_credentials.join(", ")}`, "warn"));
  else flags.push(badge("ready to run", "ok"));

  const argRows = Object.entries(p.arguments || {})
    .map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(typeof v === "string" ? v : JSON.stringify(v))}</dd>`)
    .join("");

  return `<div class="approval-card">
    <div class="approval-head">
      <span class="tile-num warn-text" style="font-size:1.2rem">⚠</span>
      <h3 class="grow">${esc(a.title)}</h3>
      ${badge(p.tool || a.tool, "")}
    </div>
    <div class="approval-what">${esc(p.action || "")}</div>
    ${a.command ? `<div class="small muted">From: “${esc(a.command.slice(0, 140))}”</div>` : ""}
    ${argRows ? `<dl class="approval-args">${argRows}</dl>` : ""}
    <div class="approval-flags">${flags.join("")}</div>
    <div class="approval-note ${p.ready ? "ready" : "blocked"}">${esc(p.note || "")}</div>
    <div class="approval-actions">
      <button class="btn approve" data-approve-step="${esc(a.task_id)}">Approve and run</button>
      <button class="btn reject" data-reject-step="${esc(a.task_id)}">Reject</button>
    </div>
  </div>`;
}

async function decide(tid, action) {
  const verb = action === "approve" ? "approve" : "reject";
  if (!confirm(`Are you sure you want to ${verb} this action?`)) return;
  try {
    if (action === "approve") await API.approve(tid, "approved from phone");
    else await API.reject(tid, "rejected from phone");
    await refreshTask(tid);
    await syncNow(false);
    await renderAll();
    toast(action === "approve" ? "Approved — the step will run" : "Rejected — the step will be skipped", "ok");
  } catch (e) { toast(`${verb} failed: ${e.message}`, "err"); }
}

function actionRow(a) {
  const cls = { open: "warn", in_progress: "run", done: "ok", cancelled: "muted", blocked: "err" }[a.status] || "";
  return `<div class="card action">
    <div class="row"><div class="grow"><strong>${esc(a.title)}</strong></div>${badge(a.status, cls)}</div>
    ${a.description ? `<div>${esc(a.description)}</div>` : ""}
    ${a.why ? `<div class="small muted">Why: ${esc(a.why)}</div>` : ""}
    ${a.evidence ? `<div class="small muted">Evidence: ${esc(a.evidence)}</div>` : ""}
    ${a.link ? `<div class="small"><a href="${esc(a.link)}" target="_blank" rel="noopener">${esc(a.link)}</a></div>` : ""}
    ${a.next_step ? `<div class="small"><strong>Next step:</strong> ${esc(a.next_step)}</div>` : ""}
    ${a.est_cost ? `<div class="small muted">Est. cost: ${esc(a.est_cost)}</div>` : ""}
    ${a.risk ? `<div class="small muted">Risk: ${esc(a.risk)}</div>` : ""}
    ${a.draft ? `<details><summary class="small">Draft (not sent)</summary><pre class="preview">${esc(a.draft)}</pre></details>` : ""}
    ${a.notes ? `<div class="small muted">Notes: ${esc(a.notes)}</div>` : ""}
    <div class="row gap wrap">
      <button class="btn tiny" data-action-status="${esc(a.id)}" data-status="in_progress">Start</button>
      <button class="btn tiny primary" data-action-status="${esc(a.id)}" data-status="done">Mark done</button>
      <button class="btn tiny" data-action-status="${esc(a.id)}" data-status="blocked">Blocked</button>
      <button class="btn tiny danger" data-action-status="${esc(a.id)}" data-status="cancelled">Dismiss</button>
      <button class="btn tiny" data-action-note="${esc(a.id)}">Add note</button>
    </div>
  </div>`;
}

async function updateAction(id, status) {
  const patch = { status };
  const note = prompt("Optional note / evidence to attach (cancel to skip):");
  if (note) patch.notes = note;
  // Update locally first so it works offline, then push to the server.
  const local = await DB.get("human_actions", id);
  if (local) await DB.put("human_actions", { ...local, ...patch, updated_at: Date.now() / 1000 });
  if (state.online && state.authed) {
    try { const updated = await API.updateHumanAction(id, patch); await DB.put("human_actions", updated); }
    catch (e) { toast("Saved locally; server update failed: " + e.message, "warn"); }
  } else {
    await DB.put("outbox", { id: `ha_${id}_${Date.now()}`, command: `human_action_update:${id}`, kind: "general" });
  }
  await renderActions();
  await renderWorkspace();
}

/* ---- Settings ---- */
async function renderSettings() {
  let s = null;
  try { s = await API.settings(); } catch {}
  const root = $("#settings-body");
  const est = await DB.storageEstimate();
  const localCounts = {};
  for (const name of ["projects", "tasks", "events", "findings", "human_actions"]) {
    localCounts[name] = await DB.count(name);
  }
  const lastSync = await DB.getMeta("last_sync", null);

  // Watchdog status is fetched live so the card reflects the running backend.
  API.watchdog().then((w) => {
    const el = $("#watchdog-status");
    if (!el) return;
    el.textContent = w.enabled
      ? `${w.running ? "Running" : "Stopped"} · every ${Math.round(w.interval_seconds)}s · ` +
        `${w.ticks} check(s), ${w.artifacts_checked} site(s) checked, ` +
        `${w.artifacts_repaired} repaired, ${w.artifacts_failed} failed.`
      : "Disabled. Set WATCHDOG_ENABLED=true to turn self-healing back on.";
  }).catch(() => {
    const el = $("#watchdog-status");
    if (el) el.textContent = "Status unavailable (offline or signed out).";
  });

  root.innerHTML = `
    <div class="card">
      <h3>Model providers</h3>
      <p class="small muted">Free options first. Add a key and it is used automatically;
        without one the keyless default is used. Keys are stored server-side and never
        returned to this page.</p>
      ${s && s.provider_catalog ? s.provider_catalog.map(p => `
        <div class="row gap wrap provider-row">
          <span class="grow">
            <strong>${esc(p.label)}</strong>
            ${p.recommended ? badge("recommended", "ok") : ""}
            ${p.paid ? badge("paid", "warn") : ""}
            ${p.keyless ? badge("no key needed", "ok") : ""}
            <span class="small muted"> — ${esc(p.note)}</span>
          </span>
          ${badge(p.configured ? "configured" : "not configured", p.configured ? "ok" : "muted")}
          ${p.signup_url ? `<a class="btn tiny" href="${esc(p.signup_url)}" target="_blank" rel="noopener noreferrer">Get key</a>` : ""}
          ${p.limits_url ? `<a class="btn tiny" href="${esc(p.limits_url)}" target="_blank" rel="noopener noreferrer">Limits</a>` : ""}
        </div>`).join("")
        : (s ? Object.entries(s.provider_status).map(([k, v]) =>
          `<div class="row"><span class="grow">${esc(k)}</span>${badge(v ? "configured" : "not configured", v ? "ok" : "muted")}</div>`).join("")
          : `<p class="muted">Server unreachable.</p>`)}
      ${s ? `<p class="small muted">Default: ${esc(s.default_provider)} · current models:
        ${Object.entries(s.models).map(([k, v]) => `${esc(k)}=${esc(v)}`).join(", ")}</p>` : ""}
      <details><summary>Add or update provider credentials (stored server-side only)</summary>
        <div class="form-grid">
          <input id="sec-groq" placeholder="Groq API key" autocomplete="off">
          <input id="sec-gemini" placeholder="Gemini API key" autocomplete="off">
          <input id="sec-cerebras" placeholder="Cerebras API key" autocomplete="off">
          <input id="sec-github" placeholder="GitHub Models token" autocomplete="off">
          <input id="sec-mistral" placeholder="Mistral API key" autocomplete="off">
          <input id="sec-openrouter" placeholder="OpenRouter API key" autocomplete="off">
          <input id="sec-openai" placeholder="OpenAI API key" autocomplete="off">
          <input id="sec-baseurl" placeholder="Custom OpenAI-compatible base URL">
          <input id="sec-model" placeholder="Custom model name">
          <input id="sec-openalex" placeholder="OpenAlex key (optional)">
        </div>
        <button class="btn primary" id="save-secrets">Save credentials</button>
        <button class="btn" id="probe-model">Test model</button>
        <pre id="probe-result" class="preview"></pre>
      </details>
    </div>

    <div class="card">
      <div class="row gap wrap">
        <h3 class="grow">Account-wide credentials</h3>
        <button class="btn tiny" id="toggle-global-creds">Show</button>
      </div>
      <p class="small muted">Model providers and research keys that apply to every project.
        Per-project accounts (email, publishing, shops) live in each project's workspace.</p>
      <div id="global-creds" style="display:none"></div>
    </div>

    <div class="card">
      <h3>How far it may go on its own (autonomy)</h3>
      <p class="small muted">This is the main dial. It decides what the agent does without asking you.</p>
      <div id="autonomy-choices"></div>
      <p class="small" id="autonomy-explain"></p>
      <label class="row"><input type="checkbox" id="pref-auto-continue"
        ${s && s.preferences && s.preferences.auto_continue ? "checked" : ""}>
        <span class="grow">Let it queue the next task itself when one finishes</span></label>
      <p class="small muted">When on, after a task finishes cleanly the agent may queue one follow-up
        task for the same project, so you do not have to hand it the next move. It never does this while
        it is waiting on you, and never more than
        ${s && s.preferences ? esc(String(s.preferences.continue_budget)) : "3"} follow-ups per project.</p>
      <button class="btn primary" id="save-operator">Save</button>
      <span id="operator-result" class="small muted"></span>
    </div>

    <div class="card">
      <h3>Reactive loop (adaptive execution)</h3>
      <p class="small muted">When on, the model reviews a brief of what the task has found after each
        step and may add a step, revise the remaining plan, or stop early. Every proposal is validated
        against the tool registry before anything runs; duplicates are ignored; failures fall back to the
        original plan. It costs one model call per step. On by default.</p>
      <label class="row"><input type="checkbox" id="pref-reactive"
        ${s && s.preferences && s.preferences.reactive ? "checked" : ""}> <span>Enable the reactive loop</span></label>
      <button class="btn" id="save-reactive">Save</button>
      <span id="reactive-result" class="small muted"></span>
    </div>

    <div class="card">
      <h3>Self-healing (verify &amp; repair)</h3>
      <p class="small muted">Generated sites are run and checked automatically — once right after they are
        built, and again on a timer. When a check fails, the app fixes it by itself: it applies a known
        repair, or rebuilds the file from its template, and re-runs the checks. If it still cannot fix it,
        it asks the model for a patch and applies it only if it is valid. A site the whole ladder cannot
        fix is held and you are asked to review it.</p>
      <div id="watchdog-status" class="small muted">Checking…</div>
      <button class="btn" id="watchdog-run">Run a check now</button>
    </div>

    <div class="card">
      <h3>Self-improvement (add tools over time)</h3>
      <p class="small muted">The agent can look for a free tool it lacks and put it in your queue for
        review. It only ever <strong>proposes</strong> — it cannot write or run code by itself. If you
        approve a proposal, the code is written and then checked by a static safety pass; anything that
        could escape the app's controls (processes, direct network, credential access) is refused before
        it is saved. An approved tool loads only when the switch below is on, and only for the exact
        bytes you approved — editing it afterwards cancels the approval.</p>
      <div id="self-improve-status" class="small muted">Checking…</div>
      <div class="row gap wrap" style="margin-top:8px">
        <button class="btn" id="run-scout">Look for a tool now</button>
      </div>
      <div id="self-improve-proposals"></div>
    </div>

    <div class="card">
      <h3>Tool permissions</h3>
      <p class="small muted">Tools marked <em>external effects</em> change something outside this
        app — publishing a site, sending email, preparing an order, or assembling a registration
        filing. They are off until you switch them on here. Even when on, each individual action
        pauses for your approval before it runs. Nothing here can spend money.</p>
      <div id="tool-list"><p class="muted small">Loading…</p></div>
    </div>

    <div class="card">
      <h3>Connected services</h3>
      <p class="small muted">This is what lets the agent actually launch work rather than hand you
        files: push the site to a repository, deploy it live, publish to WordPress, or research and
        run ads. Each service is off until its credential is present on the server. The agent never
        sees the value — only whether it exists.</p>
      <div id="connector-list"><p class="muted small">Loading…</p></div>
    </div>

    <div class="card" id="payments-card">
      <h3>Accept payments (UPI)</h3>
      <p class="small muted">Enter your UPI ID once. The agent can then read it to embed a
        payment inlet and order form in any site it builds. It can <strong>use</strong> this
        detail but never <strong>change</strong> it: editing the UPI ID or password always
        asks for the password below, even while you are signed in. Money can only come
        <strong>in</strong> through this — nothing here can pay money out.</p>
      <div id="payments-body"><p class="muted small">Loading…</p></div>
    </div>

    <div class="card">
      <h3>Worker &amp; usage</h3>
      ${s ? `<div class="row"><span class="grow">Global pause</span>${badge(s.worker.global_paused ? "paused" : "running", s.worker.global_paused ? "warn" : "ok")}</div>
      <div class="row"><span class="grow">Model calls</span><span>${s.usage.calls}</span></div>
      <div class="row"><span class="grow">Tokens (in/out)</span><span>${s.usage.prompt_tokens}/${s.usage.completion_tokens}</span></div>
      <div class="row"><span class="grow">Estimated cost</span><span>$${s.usage.est_cost_usd}</span></div>
      <p class="small muted">Limits: max ${s.limits.max_steps} steps/task, ${s.limits.max_concurrent_tasks} concurrent,
        tool timeout ${s.limits.tool_timeout}s,
        approval for effectful tools: ${s.limits.require_approval_for_effects ? "required" : "off"}.</p>` : ""}
    </div>

    <div class="card">
      <h3>Storage &amp; synchronisation</h3>
      <div class="row"><span class="grow">Browser storage used</span><span>${fmtBytes(est.usage)} of ${fmtBytes(est.quota)} (${est.percent.toFixed(1)}%)</span></div>
      <div class="row"><span class="grow">Last sync</span><span>${lastSync ? new Date(lastSync).toLocaleString() : "never"}</span></div>
      <div class="row"><span class="grow">Local records</span><span>${Object.entries(localCounts).map(([k, v]) => `${k}:${v}`).join(" ")}</span></div>
      <p class="small muted">Browser storage can be cleared by the system or by clearing site data.
        Export a backup and keep it outside the browser. This is the only reliable copy.</p>
    </div>

    <div class="card">
      <h3>Backup, export &amp; restore</h3>
      <input id="backup-pass" type="password" placeholder="Optional passphrase to encrypt the backup">
      <div class="row gap wrap">
        <button class="btn primary" id="export-local">Export local backup</button>
        <button class="btn" id="export-server">Export server copy</button>
        <label class="btn" for="import-file">Import backup</label>
        <input id="import-file" type="file" accept=".json,.txt" style="display:none">
      </div>
      <pre id="backup-result" class="preview"></pre>
    </div>

    <div class="card">
      <h3>Privacy</h3>
      <p class="small muted">Commands, plan steps and evidence excerpts are sent to the configured model
        provider to produce plans and reports. Credentials stay on the server. Use "Minimise data sent to
        providers" to send shorter evidence excerpts.</p>
      <label class="row"><input type="checkbox" id="privacy-min" ${s && s.preferences.privacy_minimize_payloads ? "checked" : ""}>
        <span class="grow">Minimise data sent to model providers</span></label>
      <label class="row"><input type="checkbox" id="use-planner" ${s && s.preferences.use_model_planner ? "checked" : ""}>
        <span class="grow">Let the model write plans (otherwise use the deterministic template)</span></label>
      <button class="btn" id="save-prefs">Save preferences</button>
      <button class="btn danger" id="wipe-local">Delete all local data</button>
    </div>

    <div class="card">
      <h3>Install on Android</h3>
      <ol class="small">
        <li>Open this page in Chrome on the phone.</li>
        <li>Tap the three-dot menu, then <strong>Add to Home screen</strong> (or <strong>Install app</strong>).</li>
        <li>Launch it from the home screen icon. It opens full-screen and works offline for saved records.</li>
      </ol>
      <p class="small muted">What works offline: reading all saved records and the whole interface.
        What does not: running tasks, which requires the backend.</p>
    </div>`;

  bindSettings(s);
  renderAutonomy(s);
  renderPayments();
  loadTools();
  loadConnectors();
}

const AUTONOMY_LEVELS = [
  { id: "report", label: "Report only",
    blurb: "Researches and writes reports. Never acts outside the app — no publishing, no messages, no spending." },
  { id: "assist", label: "Assist (recommended)",
    blurb: "Reports, plus reversible actions such as building and publishing a site — each one waits for your approval. Spending, email and legal steps always wait." },
  { id: "operate", label: "Operate",
    blurb: "Runs reversible actions (build, publish, deploy) without stopping. Spending money, emailing a third party and legal steps still always wait for you." },
];

function renderAutonomy(s) {
  const root = $("#autonomy-choices");
  if (!root) return;
  const current = (s && s.preferences && s.preferences.autonomy) || "assist";
  root.innerHTML = AUTONOMY_LEVELS.map((l) => `
    <label class="row tool" style="cursor:pointer">
      <input type="radio" name="autonomy" value="${l.id}" ${l.id === current ? "checked" : ""}>
      <div class="grow">
        <strong>${esc(l.label)}</strong>
        <div class="small muted">${esc(l.blurb)}</div>
      </div>
    </label>`).join("");
  const explain = $("#autonomy-explain");
  if (explain) explain.textContent = (s && s.preferences && s.preferences.autonomy_summary) || "";
  $$('input[name="autonomy"]').forEach((r) => r.onchange = () => {
    const chosen = AUTONOMY_LEVELS.find((l) => l.id === r.value);
    if (explain && chosen) explain.textContent = chosen.blurb;
  });
}

async function loadTools() {
  try {
    const { tools } = await API.tools();
    $("#tool-list").innerHTML = tools.map((t) => `
      <div class="row tool">
        <div class="grow">
          <strong>${esc(t.name)}</strong>
          <div class="small muted">${esc(t.description)}</div>
          <div class="small">${badge(t.implemented ? "implemented" : "not implemented", t.implemented ? "ok" : "muted")}
            ${t.tested ? badge("tested", "ok") : badge("untested", "wait")}
            ${t.effects ? badge("external effects", "err") : ""}
            ${t.requires_credentials.length ? badge("needs credentials", "warn") : ""}
            <span class="muted">timeout ${t.timeout}s</span></div>
        </div>
        <label class="switch"><input type="checkbox" data-tool="${esc(t.name)}" ${t.enabled ? "checked" : ""}></label>
      </div>`).join("");
    $$("[data-tool]").forEach((cb) => cb.onchange = async () => {
      const perms = {};
      $$("[data-tool]").forEach((c) => { perms[c.dataset.tool] = c.checked; });
      try { await API.updateSettings({ tool_permissions: perms }); toast("Permissions saved", "ok"); }
      catch (e) { toast("Failed: " + e.message, "err"); }
    });
  } catch {
    $("#tool-list").innerHTML = `<p class="muted small">Server unreachable; permissions unavailable offline.</p>`;
  }
}

async function loadConnectors() {
  const el = $("#connector-list");
  if (!el) return;
  try {
    const { services } = await API.connectors();
    el.innerHTML = services.map((c) => `
      <div class="row tool">
        <div class="grow">
          <strong>${esc(c.service)}</strong>
          <div class="small muted">${esc(c.enables)}</div>
          <div class="small">${badge(c.connected ? "connected" : "not connected", c.connected ? "ok" : "muted")}
            <span class="muted">needs ${esc(c.credential)}</span></div>
          ${c.connected ? "" : `<div class="small muted">How to get it: ${esc(c.how_to_get)}</div>`}
        </div>
      </div>`).join("");
  } catch {
    el.innerHTML = `<p class="muted small">Server unreachable; connector status unavailable offline.</p>`;
  }
}

async function renderPayments() {
  const root = $("#payments-body");
  if (!root) return;
  let p = null;
  try { p = await API.payments(); } catch (e) { root.innerHTML = `<p class="muted">Could not load payment settings: ${esc(e.message)}</p>`; return; }

  if (!p.configured) {
    root.innerHTML = `
      <div class="row"><span class="grow">Status</span>${badge("not set up", "muted")}</div>
      <p class="small muted">No UPI ID is saved. Sites the agent builds will show a pay page that
        says payment is not set up, instead of a broken link.</p>
      <div class="form-grid">
        <input id="upi-id" placeholder="Your UPI ID, e.g. yourname@okhdfcbank" autocomplete="off" inputmode="email">
        <input id="upi-name" placeholder="Payee name shown to buyers (optional)" autocomplete="off">
        <input id="upi-pass" type="password" placeholder="Set a password (min 6 characters)" autocomplete="new-password">
        <input id="upi-pass2" type="password" placeholder="Repeat the password" autocomplete="new-password">
      </div>
      <button class="btn primary" id="upi-save">Save payment details</button>
      <p id="upi-result" class="small"></p>`;
    $("#upi-save").onclick = async () => {
      const upi = $("#upi-id").value.trim();
      const name = $("#upi-name").value.trim();
      const p1 = $("#upi-pass").value, p2 = $("#upi-pass2").value;
      const out = $("#upi-result");
      if (p1 !== p2) { out.textContent = "The two passwords do not match."; out.className = "small err-text"; return; }
      if (p1.length < 6) { out.textContent = "Password must be at least 6 characters."; out.className = "small err-text"; return; }
      out.textContent = "Saving…"; out.className = "small muted";
      try {
        await API.paymentsSetup({ upi_id: upi, password: p1, payee_name: name, currency: "INR" });
        toast("Payment details saved", "ok");
        await renderPayments();
      } catch (e) { out.textContent = "Failed: " + e.message; out.className = "small err-text"; }
    };
    return;
  }

  // Configured: show masked ID and a password-gated edit form.
  root.innerHTML = `
    <div class="row"><span class="grow">Status</span>${badge("set up", "ok")}</div>
    <div class="row"><span class="grow">UPI ID</span><code>${esc(p.upi_id_masked)}</code></div>
    <div class="row"><span class="grow">Payee name</span><span>${esc(p.payee_name || "—")}</span></div>
    <div class="row"><span class="grow">Last changed</span><span>${p.updated_at ? new Date(p.updated_at * 1000).toLocaleString() : "—"}</span></div>
    <div class="row gap wrap" style="margin-top:8px">
      <a class="btn" href="/api/payments/qr.svg" target="_blank" rel="noopener">View payment QR</a>
    </div>
    <details>
      <summary>Change the UPI ID or password (password required)</summary>
      <div class="form-grid">
        <input id="upi-cur" type="password" placeholder="Current password" autocomplete="current-password">
        <input id="upi-new" placeholder="New UPI ID (leave blank to keep)" autocomplete="off" inputmode="email">
        <input id="upi-newname" placeholder="New payee name (leave blank to keep)" autocomplete="off">
        <input id="upi-newpass" type="password" placeholder="New password (leave blank to keep)" autocomplete="new-password">
      </div>
      <button class="btn primary" id="upi-change">Apply change</button>
      <p id="upi-result" class="small"></p>
    </details>`;
  $("#upi-change").onclick = async () => {
    const out = $("#upi-result");
    const payload = { current_password: $("#upi-cur").value };
    const newUpi = $("#upi-new").value.trim();
    const newName = $("#upi-newname").value.trim();
    const newPass = $("#upi-newpass").value;
    if (newUpi) payload.upi_id = newUpi;
    if (newName) payload.payee_name = newName;
    if (newPass) payload.new_password = newPass;
    if (Object.keys(payload).length === 1) {
      out.textContent = "Nothing to change."; out.className = "small err-text"; return;
    }
    out.textContent = "Applying…"; out.className = "small muted";
    try {
      await API.paymentsChange(payload);
      toast("Payment details updated", "ok");
      await renderPayments();
    } catch (e) { out.textContent = "Failed: " + e.message; out.className = "small err-text"; }
  };
}

function bindSettings(s) {
  const saveSecrets = $("#save-secrets");
  if (saveSecrets) saveSecrets.onclick = async () => {
    const patch = {};
    const map = { "sec-groq": "groq_api_key", "sec-gemini": "gemini_api_key",
                  "sec-cerebras": "cerebras_api_key", "sec-github": "github_models_token",
                  "sec-mistral": "mistral_api_key",
                  "sec-openrouter": "openrouter_api_key", "sec-openai": "openai_api_key",
                  "sec-baseurl": "openai_base_url", "sec-model": "openai_model",
                  "sec-openalex": "openalex_api_key" };
    for (const [id, field] of Object.entries(map)) {
      const v = $(`#${id}`).value.trim();
      if (v) patch[field] = v;
    }
    if (!Object.keys(patch).length) { toast("Nothing to save", "warn"); return; }
    try {
      const res = await API.updateSecrets(patch);
      toast("Credentials saved", "ok");
      Object.keys(map).forEach((id) => { const el = $(`#${id}`); if (el) el.value = ""; });
      await renderSettings();
    } catch (e) { toast("Failed: " + e.message, "err"); }
  };
  const probe = $("#probe-model");
  if (probe) probe.onclick = async () => {
    $("#probe-result").textContent = "Testing…";
    try {
      const res = await API.probeModel({ prompt: "Reply with the single word: ready" });
      $("#probe-result").textContent = `OK via ${res.provider}/${res.model}: ${res.text}`;
    } catch (e) { $("#probe-result").textContent = "Failed: " + e.message; }
  };
  const saveReactive = $("#save-reactive");
  if (saveReactive) saveReactive.onclick = async () => {
    const on = $("#pref-reactive").checked;
    const out = $("#reactive-result");
    out.textContent = "Saving…";
    try {
      await API.updateSettings({ reactive: on });
      out.textContent = on ? "Reactive loop enabled." : "Reactive loop disabled.";
      toast("Settings saved", "ok");
    } catch (e) { out.textContent = "Failed: " + e.message; }
  };
  const saveOperator = $("#save-operator");
  if (saveOperator) saveOperator.onclick = async () => {
    const picked = $$('input[name="autonomy"]').find((r) => r.checked);
    const out = $("#operator-result");
    out.textContent = "Saving…";
    try {
      await API.updateSettings({
        autonomy: picked ? picked.value : undefined,
        auto_continue: $("#pref-auto-continue").checked,
      });
      out.textContent = "Saved. This applies to the next task.";
      toast("Operator settings saved", "ok");
    } catch (e) { out.textContent = "Failed: " + e.message; }
  };
  const credToggle = $("#toggle-global-creds");
  if (credToggle) credToggle.onclick = async () => {
    const box = $("#global-creds");
    const showing = box.style.display !== "none";
    box.style.display = showing ? "none" : "block";
    credToggle.textContent = showing ? "Show" : "Hide";
    if (!showing) await renderCredentials(box, null);
  };
  const watchdogRun = $("#watchdog-run");
  if (watchdogRun) watchdogRun.onclick = async () => {
    watchdogRun.disabled = true;
    $("#watchdog-status").textContent = "Running a check over generated sites…";
    try {
      const res = await API.watchdogRun();
      const st = res.state;
      $("#watchdog-status").textContent =
        `Checked ${st.artifacts_checked} site(s); repaired ${st.artifacts_repaired}, ` +
        `failed ${st.artifacts_failed}. ${st.watching} site(s) monitored.`;
      toast("Check complete", "ok");
    } catch (e) {
      $("#watchdog-status").textContent = "Check failed: " + e.message;
      toast("Check failed: " + e.message, "err");
    } finally { watchdogRun.disabled = false; }
  };

  // Self-improvement: status, manual scout run, and proposal approval.
  const renderSelfImprove = (st) => {
    const box = $("#self-improve-status");
    if (!box) return;
    const props = st.proposals || [];
    box.innerHTML =
      `${badge(st.scout_enabled ? "scout on" : "scout off", st.scout_enabled ? "ok" : "muted")}
       ${badge(st.generated_tools_enabled ? "generated tools on" : "generated tools off",
               st.generated_tools_enabled ? "warn" : "muted")}
       <span class="small muted"> — looks for a tool every ${esc(String(st.scout_interval_days))} days${
         st.last_scout_run ? `, last run ${new Date(st.last_scout_run * 1000).toLocaleDateString()}` : ""}.
       Both switches are set by environment variables (TOOL_SCOUT_ENABLED,
       GENERATED_TOOLS_ENABLED) and are off until you turn them on.</span>`;
    const list = $("#self-improve-proposals");
    if (list) {
      list.innerHTML = props.length ? props.map((p) => `
        <div class="card" style="margin-top:8px">
          <strong>${esc(p.title)}</strong>
          ${p.consequence ? badge(p.consequence, p.consequence === "read" ? "ok" : "warn") : ""}
          <p class="small">${esc(p.description)}</p>
          <p class="small muted">${esc(p.evidence || "").slice(0, 600)}</p>
          ${p.link ? `<a class="btn tiny" href="${esc(p.link)}" target="_blank" rel="noopener noreferrer">Open source</a>` : ""}
          <div class="small muted">${esc(p.est_cost || "")}</div>
        </div>`).join("") : `<p class="small muted">No tool proposals waiting.</p>`;
    }
    const rej = st.rejected || [];
    if (rej.length && list) {
      list.innerHTML += `<p class="small muted">${rej.length} file(s) were refused by the safety
        check and are not loaded:</p>` + rej.map((r) =>
        `<div class="small muted">• ${esc(r.file)}: ${esc(r.reason).slice(0, 200)}</div>`).join("");
    }
  };
  API.selfImprovement().then(renderSelfImprove).catch(() => {
    const el = $("#self-improve-status");
    if (el) el.textContent = "Status unavailable (offline or signed out).";
  });
  const runScout = $("#run-scout");
  if (runScout) runScout.onclick = async () => {
    runScout.disabled = true;
    $("#self-improve-status").textContent = "Researching free tools…";
    try {
      const res = await API.runScout();
      if (res.proposed) {
        toast("Proposal added to your queue", "ok");
      } else {
        toast("Nothing worth adding: " + (res.reason || "").slice(0, 120), "ok");
      }
      renderSelfImprove(await API.selfImprovement());
    } catch (e) {
      toast("Scout failed: " + e.message, "err");
    } finally { runScout.disabled = false; }
  };
  const exportLocal = $("#export-local");
  if (exportLocal) exportLocal.onclick = async () => {
    const pass = $("#backup-pass").value;
    try {
      const out = await DB.exportAll({ passphrase: pass });
      download(out.filename, out.content);
      // Verify the backup was actually written by re-reading it.
      const parsed = JSON.parse(out.content);
      const verified = out.encrypted ? "encrypted backup created" :
        `verified: ${Object.values(parsed.counts).reduce((a, b) => a + b, 0)} records, checksum ${parsed.integrity.value.slice(0, 12)}…`;
      $("#backup-result").textContent = `Backup saved as ${out.filename}. ${verified}`;
      await DB.setMeta("last_backup", Date.now());
    } catch (e) { $("#backup-result").textContent = "Export failed: " + e.message; }
  };
  const exportServer = $("#export-server");
  if (exportServer) exportServer.onclick = async () => {
    try {
      const data = await API.exportServer();
      download(`operator-server-export-${Date.now()}.json`, JSON.stringify(data, null, 2));
      $("#backup-result").textContent = "Server export saved.";
    } catch (e) { $("#backup-result").textContent = "Server export failed: " + e.message; }
  };
  const importFile = $("#import-file");
  if (importFile) importFile.onchange = async (ev) => {
    const file = ev.target.files[0];
    if (!file) return;
    const text = await file.text();
    const pass = $("#backup-pass").value;
    try {
      const report = await DB.importAll(text, { passphrase: pass });
      const total = Object.values(report.imported).reduce((a, b) => a + b, 0);
      $("#backup-result").textContent =
        `Imported ${total} records. Skipped ${report.duplicates} duplicates already present. ` +
        JSON.stringify(report.imported);
      await renderAll();
    } catch (e) { $("#backup-result").textContent = "Import failed: " + e.message; }
  };
  const savePrefs = $("#save-prefs");
  if (savePrefs) savePrefs.onclick = async () => {
    try {
      await API.updateSettings({
        privacy_minimize_payloads: $("#privacy-min").checked,
      });
      toast("Preferences saved", "ok");
    } catch (e) { toast("Failed: " + e.message, "err"); }
  };
  const wipe = $("#wipe-local");
  if (wipe) wipe.onclick = async () => {
    if (!confirm("Delete ALL local records on this device? Export a backup first. This cannot be undone.")) return;
    await DB.clearAll();
    toast("Local data deleted", "ok");
    await renderAll();
  };
}

function download(filename, content) {
  const blob = new Blob([content], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url; a.download = filename;
  document.body.appendChild(a); a.click();
  setTimeout(() => { URL.revokeObjectURL(url); a.remove(); }, 500);
}

/* ---- command form ---- */
document.addEventListener("DOMContentLoaded", () => {
  $("#command-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const command = $("#command-input").value.trim();
    if (!command) return;
    const kind = $("#kind-select").value;
    const projectId = $("#project-select").value || null;
    const clientTaskId = `local_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;

    if (!state.online || !state.authed) {
      await DB.queueCommand({ command, kind, project_id: projectId, client_task_id: clientTaskId });
      toast("Offline: command queued and will run when you reconnect", "warn", 4500);
      $("#command-input").value = "";
      return;
    }
    try {
      const res = await API.submitCommand({
        command, kind, project_id: projectId, client_task_id: clientTaskId,
      });
      await DB.put("tasks", res.task);
      if (res.task && res.task.project_id) {
        try { const p = await API.project(res.task.project_id); await DB.put("projects", p.project); } catch {}
      }
      $("#command-input").value = "";
      toast("Task submitted", "ok");
      await loadProjects();
      await renderAll();
    } catch (err) {
      toast("Submit failed: " + err.message, "err");
    }
  });
  $("#preview-btn").addEventListener("click", async () => {
    const command = $("#command-input").value.trim();
    if (!command) { toast("Enter a command first", "warn"); return; }
    if (!state.online || !state.authed) { toast("Offline: preview needs the backend", "warn"); return; }
    try {
      const res = await API.previewCommand({ command, kind: $("#kind-select").value });
      $("#preview-body").innerHTML = res.plan.map((s) =>
        `<div class="step"><span class="dot"></span><span class="grow">${esc(s.title)}
          <span class="muted small">[${esc(s.tool)}]</span></span>
          ${s.effects ? badge("effects", "err") : ""}</div>`).join("") +
        `<p class="small muted">Plan source: ${esc(res.source)}.
          ${res.requires_approval ? "This plan contains steps with external effects and will pause for your approval." : ""}</p>`;
      $("#preview-card").style.display = "block";
    } catch (e) { toast("Preview failed: " + e.message, "err"); }
  });
  $("#ledger-filter").addEventListener("input", renderLedger);
  $("#ledger-level").addEventListener("change", renderLedger);
});
