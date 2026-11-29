// Platter app-shell service worker (rider PWA). Deliberately tiny: it only lets the installed
// rider app open when the network blips. It never touches the API, the event streams, map tiles or
// anything cross-origin — those must always be live.
const CACHE = "platter-shell-v3";
const SHELL = ["/rider", "/favicon.svg"];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(CACHE)
      .then((c) => c.addAll(SHELL))
      .catch(() => undefined)
      .then(() => self.skipWaiting()),
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return; // map tiles, fonts: straight to the network
  if (url.pathname.startsWith("/api/")) return; // API + EventSource: never cached
  if ((req.headers.get("accept") || "").includes("text/event-stream")) return;
  if (req.mode !== "navigate") return; // assets are content-hashed; the browser cache handles them

  if (!url.pathname.startsWith("/rider")) return; // the offline shell is the rider app's only

  event.respondWith(
    fetch(req).catch(() =>
      caches.match("/rider").then((hit) => hit || new Response("Offline", { status: 503, headers: { "Content-Type": "text/plain" } })),
    ),
  );
});

// v2 Web Push: the API sends fixed templates { title, body, url, tag }; a click opens that page
// (same origin only), reusing an open tab when there is one. v3: a job offer also carries
// `offer_id` and an Accept button, which answers the offer from the lock screen with the rider's
// own session cookie and then opens the job.
self.addEventListener("push", (event) => {
  let d = {};
  try {
    d = event.data ? event.data.json() : {};
  } catch {
    d = {};
  }
  const title = typeof d.title === "string" ? d.title : "Platter";
  const offer = typeof d.offer_id === "string" && /^[0-9a-f-]{36}$/.test(d.offer_id) ? d.offer_id : null;
  event.waitUntil(
    self.registration.showNotification(title, {
      body: typeof d.body === "string" ? d.body : "",
      tag: typeof d.tag === "string" ? d.tag : undefined,
      icon: "/apple-icon.png",
      badge: "/apple-icon.png",
      requireInteraction: !!offer, // an offer waits on screen for its 30 s
      actions: offer ? [{ action: "accept", title: "Accept" }] : [],
      data: { url: typeof d.url === "string" ? d.url : "/", offer },
    }),
  );
});

function openPage(url) {
  return self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((tabs) => {
    const open = tabs.find((t) => new URL(t.url).pathname === url.pathname);
    if (open) return open.navigate(url.href).then((t) => (t || open).focus(), () => open.focus());
    return self.clients.openWindow(url.href);
  });
}

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const data = event.notification.data || {};
  const url = new URL(data.url || "/", self.location.origin);
  if (url.origin !== self.location.origin) return;
  if (event.action === "accept" && data.offer) {
    // Accepted or not (expired, taken), the rider app opens on what happened.
    event.waitUntil(
      fetch(`/api/rider/offers/${data.offer}/accept`, { method: "POST", credentials: "same-origin" })
        .then((r) => (r.ok ? "accepted" : "missed"), () => "missed")
        .then((result) => openPage(new URL(`/rider?offer=${data.offer}&result=${result}`, self.location.origin))),
    );
    return;
  }
  event.waitUntil(openPage(url));
});
