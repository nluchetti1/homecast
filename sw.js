// Ambrosia Wx service worker: keeps the last good copy of the page and data so it still opens with no signal.
const CACHE = "awx-v1";
const SHELL = ["./", "index.html", "boat.js", "manifest.webmanifest", "apple-touch-icon.png"];
self.addEventListener("install", e => { e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).then(() => self.skipWaiting())); });
self.addEventListener("activate", e => { e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k)))).then(() => self.clients.claim())); });
self.addEventListener("fetch", e => {
  const u = new URL(e.request.url);
  if (e.request.method !== "GET") return;
  const sameOrigin = u.origin === location.origin, lib = /cdnjs\.cloudflare\.com|fonts\.(googleapis|gstatic)\.com/.test(u.host);
  if (!sameOrigin && !lib) return;                       // live APIs and map tiles go straight to the network
  if (lib) {                                             // libraries: cache first
    e.respondWith(caches.match(e.request).then(r => r || fetch(e.request).then(res => { const c = res.clone(); caches.open(CACHE).then(x => x.put(e.request, c)); return res; })));
    return;
  }
  // page and data: network first, fall back to the last copy (data URLs carry ?t= cache-busters, so match without the query)
  e.respondWith(fetch(e.request).then(res => {
    if (res.ok) { const c = res.clone(); caches.open(CACHE).then(x => x.put(u.pathname, c)); }
    return res;
  }).catch(() => caches.match(u.pathname).then(r => r || caches.match("index.html"))));
});
