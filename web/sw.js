/* 医药问答 PWA Service Worker：缓存页面壳，动态接口始终走网络，断网时回退首页。 */
const CACHE = "medqa-shell-v2";
const SHELL = [
  "/", "/lookup", "/drugs", "/triage", "/audit", "/rag", "/mobile",
  "/manifest.json", "/icons/icon-192.png", "/icons/icon-512.png",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE)
      .then((cache) => cache.addAll(SHELL).catch(() => {}))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))
      ))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // 问答、管理、健康检查等动态数据不缓存，保证答案实时
  if (url.pathname === "/ask" || url.pathname === "/health" ||
      url.pathname.startsWith("/api/") || url.pathname.startsWith("/admin/") ||
      url.pathname.startsWith("/demo/")) {
    return;
  }

  event.respondWith(
    caches.match(req).then((hit) => {
      if (hit) return hit;
      return fetch(req).then((resp) => {
        if (resp.ok && (req.destination === "document" ||
                        url.pathname.startsWith("/icons/"))) {
          const copy = resp.clone();
          caches.open(CACHE).then((cache) => cache.put(req, copy)).catch(() => {});
        }
        return resp;
      }).catch(() => caches.match("/"));
    })
  );
});
