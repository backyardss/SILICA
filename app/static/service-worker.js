/* Service worker: keeps the app shell available offline without pinning users
 * to a stale version.
 *
 * What this can and cannot do is stated plainly in the UI:
 *   - CAN: open the app shell and read all previously saved records from
 *          IndexedDB while offline.
 *   - CANNOT: run the autonomous backend. Task execution happens on the
 *          server. Offline, the app queues commands and syncs when back online.
 *
 * Strategy is network-first for the shell and navigations: an online user always
 * gets the current version, and the cache is only a fallback for offline use.
 * Cache-first here would keep serving an old interface after an update, which is
 * exactly the failure this avoids.
 */
const CACHE = "operator-shell-v5";
const SHELL = [
  "/",
  "/static/css/app.css",
  "/static/js/app.js",
  "/static/js/db.js",
  "/static/js/api.js",
  "/static/manifest.webmanifest",
  "/static/icons/icon-192.png",
  "/static/icons/icon-512.png",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  const url = new URL(req.url);

  // Never cache API traffic; it must be live or fail.
  if (url.pathname.startsWith("/api/")) return;
  if (req.method !== "GET") return;
  if (url.origin !== self.location.origin) return;

  // Network-first: fresh when online, cache when offline.
  event.respondWith(
    fetch(req)
      .then((resp) => {
        if (resp && resp.ok) {
          const copy = resp.clone();
          caches.open(CACHE).then((c) => c.put(req, copy));
        }
        return resp;
      })
      .catch(() => caches.match(req).then((cached) => cached || caches.match("/")))
  );
});
