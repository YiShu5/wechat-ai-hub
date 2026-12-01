const scope = self.registration.scope;
const cachePrefix = `wechat-hub:${scope}:`;
const cacheName = cachePrefix + "v1";
const shellFiles = [
  "index.html", "styles.css", "app.js", "icons.js", "mock.js", "manifest.webmanifest",
  "icons/mark.svg", "icons/icon-192.png", "icons/icon-512.png",
  "icons/maskable-512.png", "icons/apple-touch-icon.png",
  "assets/lin.jpg", "assets/self.jpg", "assets/mountain.jpg", "assets/studio.jpg",
  "assets/chen.jpg", "assets/coast.jpg", "assets/cat.jpg", "assets/leaf.jpg",
  "assets/city.jpg", "assets/lake.jpg"
];
const shellUrls = new Set(shellFiles.map(file => new URL(file, scope).href));
const entryUrl = new URL("index.html", scope).href;

self.addEventListener("install", event => {
  event.waitUntil(caches.open(cacheName).then(cache =>
    cache.addAll([...shellUrls].map(url => new Request(url, { cache: "reload" })))
  ));
});

self.addEventListener("activate", event => {
  event.waitUntil((async () => {
    const oldCaches = (await caches.keys()).filter(name =>
      name.startsWith(cachePrefix) && name !== cacheName
    );
    await Promise.all(oldCaches.map(name => caches.delete(name)));
    await self.clients.claim();
  })());
});

// Prefer live files during development. Only the bundled UI and mock photos go offline.
self.addEventListener("fetch", event => {
  if (event.request.method !== "GET") return;
  const url = new URL(event.request.url);
  url.search = "";
  url.hash = "";
  const cacheKey = url.href === scope ? entryUrl : url.href;
  if (!shellUrls.has(cacheKey)) return;

  event.respondWith((async () => {
    let response;
    try {
      response = await fetch(event.request, { cache: "no-cache" });
    } catch (networkError) {
      const cached = await caches.match(cacheKey, { cacheName });
      if (cached) return cached;
      throw networkError;
    }
    if (response.ok && response.status === 200) {
      const copy = response.clone();
      event.waitUntil(caches.open(cacheName).then(cache => cache.put(cacheKey, copy)));
    }
    return response;
  })());
});
