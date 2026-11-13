/* Local permanent memory: IndexedDB.
 *
 * This is the authoritative long-term store for everything the operator
 * produces. The cloud is a replaceable worker; the phone keeps the record.
 *
 * Design notes:
 *  - Stable ids from the server are reused locally, so a re-sync upserts
 *    instead of duplicating.
 *  - Every write is incremental; we never wait for a project to finish.
 *  - A schema version + migration path means updates never silently erase data.
 *  - Export/import produces versioned JSON with a manifest and checksum.
 */
const DB_NAME = "operator_db";
const DB_VERSION = 1;

const STORES = {
  projects: { keyPath: "id", indexes: [["updated_at", "updated_at"]] },
  tasks: { keyPath: "id", indexes: [["project_id", "project_id"], ["state", "state"], ["created_at", "created_at"]] },
  steps: { keyPath: "id", indexes: [["task_id", "task_id"], ["idx", "idx"]] },
  events: { keyPath: "id", indexes: [["task_id", "task_id"], ["project_id", "project_id"], ["created_at", "created_at"]] },
  findings: { keyPath: "id", indexes: [["project_id", "project_id"]] },
  human_actions: { keyPath: "id", indexes: [["project_id", "project_id"], ["status", "status"]] },
  reports: { keyPath: "id", indexes: [["project_id", "project_id"]] },
  usage: { keyPath: "id", indexes: [["created_at", "created_at"]] },
  outbox: { keyPath: "id" },           // commands queued while offline
  meta: { keyPath: "key" },            // cursor, preferences, sync status
};

let _db = null;

function openDb() {
  if (_db) return Promise.resolve(_db);
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(DB_NAME, DB_VERSION);
    req.onupgradeneeded = (event) => {
      const db = req.result;
      const oldVersion = event.oldVersion;
      for (const [name, spec] of Object.entries(STORES)) {
        let store;
        if (!db.objectStoreNames.contains(name)) {
          store = db.createObjectStore(name, { keyPath: spec.keyPath });
        } else {
          store = req.transaction.objectStore(name);
        }
        (spec.indexes || []).forEach(([idxName, keyPath]) => {
          if (!store.indexNames.contains(idxName)) {
            store.createIndex(idxName, keyPath, { unique: false });
          }
        });
      }
      // Record the migration so we never silently wipe data on upgrade.
      const meta = req.transaction.objectStore("meta");
      meta.put({ key: "schema", value: { version: DB_VERSION, migrated_from: oldVersion, at: Date.now() } });
    };
    req.onsuccess = () => { _db = req.result; resolve(_db); };
    req.onerror = () => reject(req.error);
  });
}

function tx(storeNames, mode) {
  return openDb().then((db) => db.transaction(storeNames, mode));
}

function reqToPromise(req) {
  return new Promise((resolve, reject) => {
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

async function put(store, record) {
  const t = await tx([store], "readwrite");
  await reqToPromise(t.objectStore(store).put(record));
  return t.complete ? undefined : undefined;
}

async function putMany(store, records) {
  if (!records || !records.length) return 0;
  const t = await tx([store], "readwrite");
  const os = t.objectStore(store);
  let n = 0;
  for (const r of records) {
    if (r && r.id) { os.put(r); n++; }
  }
  await new Promise((res, rej) => { t.oncomplete = res; t.onerror = () => rej(t.error); });
  return n;
}

async function get(store, id) {
  const t = await tx([store], "readonly");
  return reqToPromise(t.objectStore(store).get(id));
}

async function all(store) {
  const t = await tx([store], "readonly");
  return reqToPromise(t.objectStore(store).getAll());
}

async function allByIndex(store, index, value) {
  const t = await tx([store], "readonly");
  return reqToPromise(t.objectStore(store).index(index).getAll(value));
}

async function del(store, id) {
  const t = await tx([store], "readwrite");
  await reqToPromise(t.objectStore(store).delete(id));
}

async function count(store) {
  const t = await tx([store], "readonly");
  return reqToPromise(t.objectStore(store).count());
}

async function getMeta(key, fallback = null) {
  const rec = await get("meta", key);
  return rec ? rec.value : fallback;
}

async function setMeta(key, value) {
  return put("meta", { key, value, at: Date.now() });
}

/* ---------------- search & filter ---------------- */
async function search(store, predicate) {
  const rows = await all(store);
  return rows.filter(predicate);
}

/* ---------------- storage estimate ---------------- */
async function storageEstimate() {
  if (navigator.storage && navigator.storage.estimate) {
    const est = await navigator.storage.estimate();
    return { usage: est.usage || 0, quota: est.quota || 0,
             percent: est.quota ? (est.usage / est.quota) * 100 : 0 };
  }
  return { usage: 0, quota: 0, percent: 0 };
}

/* ---------------- export / import ---------------- */
async function checksum(text) {
  if (window.crypto && crypto.subtle) {
    const buf = new TextEncoder().encode(text);
    const digest = await crypto.subtle.digest("SHA-256", buf);
    return Array.from(new Uint8Array(digest)).map((b) => b.toString(16).padStart(2, "0")).join("");
  }
  return "unavailable";
}

async function exportAll({ passphrase = "" } = {}) {
  const data = { version: 1, exported_at: new Date().toISOString(), stores: {} };
  for (const name of Object.keys(STORES)) {
    if (name === "outbox") continue;
    data.stores[name] = await all(name);
  }
  data.counts = Object.fromEntries(
    Object.entries(data.stores).map(([k, v]) => [k, v.length]));
  const json = JSON.stringify(data);
  data.integrity = { algorithm: "SHA-256", value: await checksum(json) };

  if (passphrase) {
    const encrypted = await encryptJson(json, passphrase);
    return { filename: `operator-backup-${Date.now()}.enc.json`,
             content: JSON.stringify({ encrypted: true, ...encrypted }), encrypted: true };
  }
  return { filename: `operator-backup-${Date.now()}.json`,
           content: JSON.stringify(data, null, 2), encrypted: false };
}

async function encryptJson(plaintext, passphrase) {
  const enc = new TextEncoder();
  const salt = crypto.getRandomValues(new Uint8Array(16));
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const keyMaterial = await crypto.subtle.importKey("raw", enc.encode(passphrase), "PBKDF2", false, ["deriveKey"]);
  const key = await crypto.subtle.deriveKey(
    { name: "PBKDF2", salt, iterations: 200000, hash: "SHA-256" },
    keyMaterial, { name: "AES-GCM", length: 256 }, false, ["encrypt"]);
  const cipher = await crypto.subtle.encrypt({ name: "AES-GCM", iv }, key, enc.encode(plaintext));
  const b64 = (arr) => btoa(String.fromCharCode(...new Uint8Array(arr)));
  return { algorithm: "AES-GCM-256/PBKDF2-200k", salt: b64(salt), iv: b64(iv), data: b64(cipher) };
}

async function decryptJson(obj, passphrase) {
  const dec = (s) => Uint8Array.from(atob(s), (c) => c.charCodeAt(0));
  const keyMaterial = await crypto.subtle.importKey("raw", new TextEncoder().encode(passphrase), "PBKDF2", false, ["deriveKey"]);
  const key = await crypto.subtle.deriveKey(
    { name: "PBKDF2", salt: dec(obj.salt), iterations: 200000, hash: "SHA-256" },
    keyMaterial, { name: "AES-GCM", length: 256 }, false, ["decrypt"]);
  const plain = await crypto.subtle.decrypt({ name: "AES-GCM", iv: dec(obj.iv) }, key, dec(obj.data));
  return new TextDecoder().decode(plain);
}

async function importAll(text, { passphrase = "" } = {}) {
  let parsed = JSON.parse(text);
  if (parsed.encrypted) {
    if (!passphrase) throw new Error("This backup is encrypted. Enter its passphrase.");
    parsed = JSON.parse(await decryptJson(parsed, passphrase));
  }
  if (!parsed.stores) throw new Error("Not a valid operator backup file.");
  const report = { imported: {}, skipped: {}, duplicates: 0 };
  for (const [name, rows] of Object.entries(parsed.stores)) {
    if (!STORES[name] || name === "outbox") continue;
    const existing = new Set((await all(name)).map((r) => r.id));
    const fresh = [];
    for (const r of rows) {
      if (!r || !r.id) continue;
      if (existing.has(r.id)) { report.duplicates++; continue; }
      fresh.push(r);
    }
    report.imported[name] = await putMany(name, fresh);
    report.skipped[name] = rows.length - fresh.length;
  }
  return report;
}

/* ---------------- offline command queue ---------------- */
async function queueCommand(cmd) {
  const id = cmd.client_task_id || `local_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
  await put("outbox", { id, ...cmd, client_task_id: id, queued_at: Date.now() });
  return id;
}

async function listOutbox() { return all("outbox"); }
async function removeOutbox(id) { return del("outbox", id); }

/* ---------------- clear ---------------- */
async function clearAll() {
  for (const name of Object.keys(STORES)) {
    const t = await tx([name], "readwrite");
    t.objectStore(name).clear();
  }
  await setMeta("cursor", 0);
}

window.OperatorDB = {
  openDb, put, putMany, get, all, allByIndex, del, count,
  getMeta, setMeta, search, storageEstimate,
  exportAll, importAll, encryptJson, decryptJson,
  queueCommand, listOutbox, removeOutbox, clearAll,
  STORES, DB_VERSION,
};
