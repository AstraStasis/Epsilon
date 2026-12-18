// Offline shell only: the page loads from cache when the PC is unreachable; nothing private is cached.
const CACHE = "epsilon-shell-v4";
const SHELL = ["./", "index.html", "style.css", "app.js", "worklet.js", "manifest.webmanifest", "icon.svg",
               "dashboard.html", "dashboard.js", "dashboard.css"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(SHELL)));
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET" || url.origin !== location.origin) return;
  const name = url.pathname.replace(/^\//, "") || "./";
  if (!SHELL.includes(name)) return;
  event.respondWith(fetch(event.request).then((response) => {
    const copy = response.clone();
    caches.open(CACHE).then((cache) => cache.put(event.request, copy));
    return response;
  }).catch(() => caches.match(event.request)));
});
