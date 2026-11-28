(function offlineWorker([version, app, css]) {
  const key = "relay-shell-" + version;
  self.addEventListener("install", (event) =>
    event.waitUntil(
      (async () => {
        await (await caches.open(key)).addAll(["/", app, css]);
        await self.skipWaiting();
      })(),
    ),
  );
  self.addEventListener("activate", (event) =>
    event.waitUntil(
      (async () => {
        await Promise.all(
          (await caches.keys())
            .filter((name) => name.startsWith("relay-shell-") && name !== key)
            .map((name) => caches.delete(name)),
        );
        await self.clients.claim();
      })(),
    ),
  );
  self.addEventListener("fetch", (event) => {
    const url = new URL(event.request.url);
    if (
      event.request.method !== "GET" ||
      url.origin !== location.origin ||
      url.search ||
      !["/", app, css].includes(url.pathname)
    )
      return;
    event.respondWith(
      (async () => {
        const cache = await caches.open(key);
        if (url.pathname !== "/") return (await cache.match(event.request)) || fetch(event.request);
        try {
          return await fetch(event.request);
        } catch {
          return (await cache.match("/")) || Response.error();
        }
      })(),
    );
  });
})(__RELAY_SHELL__);
