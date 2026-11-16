// Service worker: lets the site be installed as an app and shows push
// notifications when an agent answers. It caches nothing (always online).
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

self.addEventListener("push", (event) => {
  let d = {};
  try {
    d = event.data ? event.data.json() : {};
  } catch {
    d = { body: event.data ? event.data.text() : "" };
  }
  const icon = new URL("icons/icon-192.png", self.registration.scope).href;
  event.waitUntil(
    self.registration.showNotification(d.title || "New message", {
      body: d.body || "",
      tag: d.tag || undefined,
      renotify: Boolean(d.tag),
      icon,
      badge: icon,
      data: { url: d.url || "" },
    }),
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = new URL(event.notification.data?.url || "./", self.registration.scope).href;
  event.waitUntil(
    (async () => {
      const wins = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
      for (const w of wins) {
        if (!w.url.startsWith(self.registration.scope)) continue;
        await w.focus().catch(() => {});
        // The page opens the conversation itself (navigate() isn't reliable
        // on every phone, and a message keeps the page's state).
        w.postMessage({ type: "am-open", url });
        return;
      }
      await self.clients.openWindow(url);
    })(),
  );
});
