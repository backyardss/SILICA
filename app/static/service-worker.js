/* Service worker: caches the app shell so the interface opens offline.
 *
 * What this can and cannot do is stated plainly in the UI:
 *   - CAN: open the app shell and read all previously saved records from
 *          IndexedDB while offline.
 *   - CANNOT: run the autonomous backend. Task execution happens on the
 *          server. Offline, the app queues commands and syncs when back online.
 */
const CACHE = "operator-shell-v1";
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
  if (url.pathname.startsWith("/api/")) {
    return; // default network behaviour
  }

  if (req.method !== "GET") return;

  // App shell: cache-first so the UI opens instantly and offline.
  event.respondWith(
    caches.match(req).then((cached) => {
      const network = fetch(req)
        .then((resp) => {
          if (resp && resp.ok && url.origin === self.location.origin) {
            const copy = resp.clone();
            caches.open(CACHE).then((c) => c.put(req, copy));
          }
          return resp;
        })
        .catch(() => cached || caches.match("/"));
      return cached || network;
    })
  );
});
