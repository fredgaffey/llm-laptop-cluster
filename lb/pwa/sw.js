// lb dashboard service worker: phone alerts, and offline copies of the pages and data.
// Pushes arrive with no payload (the push service learns nothing). On each one,
// fetch /alerts from the scheduler over the tailnet and show what is wrong.
// ---- saved copies: the pages are pre-cached, and every GET of data is answered from the
// device's saved copy at once while a fresh one is fetched (pages redraw when it differs).
// Works offline too, with a banner. Logs are left out (big, and live only).
const SHELL = "lb-shell-v1", DATA = "lb-data-v1";
const PAGES = ["/dash", "/spend", "/board", "/pwa/manifest.webmanifest", "/pwa/icon-192.png",
               "/pwa/icon-512.png", "/pwa/apple-touch-icon.png"];
self.addEventListener("install", (e) => {
  self.skipWaiting();
  e.waitUntil(caches.open(SHELL).then((c) => c.addAll(PAGES)).catch(() => {}));
});
self.addEventListener("activate", (e) => e.waitUntil((async () => {
  for (const k of await caches.keys()) if (![SHELL, DATA].includes(k)) await caches.delete(k);
  await self.clients.claim();
})()));

const SKIP = [/^\/sw\.js$/, /^\/push\//, /\/logs($|\?)/, /^\/whoami$/];
async function post(msg) {
  for (const c of await self.clients.matchAll({ type: "window" })) c.postMessage(msg);
}
async function save(req, cacheName, r) {
  const body = await r.clone().arrayBuffer();
  const h = new Headers(r.headers);
  h.set("x-lb-saved", String(Date.now()));
  await (await caches.open(cacheName)).put(req, new Response(body, { status: 200, headers: h }));
  return body;
}
// Saved copy at once (fast, works offline), fresh copy fetched behind it. If the saved
// one was more than 10 s old and the fresh one differs, the page is told to redraw (its
// next fetch then gets the fresh copy, under 10 s old, so this never loops).
async function savedThenFresh(e, req, cacheName) {
  const hit = await caches.match(req, { ignoreVary: true });
  const fresh = (async () => {
    try {
      const r = await fetch(req, { signal: AbortSignal.timeout(8000) });
      if (!r.ok) return r;
      const body = await save(req, cacheName, r);
      if (hit) {
        const age = Date.now() - (Number(hit.headers.get("x-lb-saved")) || 0);
        const old = await hit.clone().arrayBuffer();
        if (age > 10000 && !same(old, body)) post({ lbFresh: new URL(req.url).pathname });
      }
      post({ lbOnline: true });
      return r;
    } catch (err) {
      post({ lbOffline: hit ? Number(hit.headers.get("x-lb-saved")) || 0 : 0 });
      if (hit) return hit;
      throw err;
    }
  })();
  if (hit) { e.waitUntil(fresh.catch(() => {})); return hit; }
  return fresh;
}
function same(a, b) {
  if (a.byteLength !== b.byteLength) return false;
  const x = new Uint8Array(a), y = new Uint8Array(b);
  for (let i = 0; i < x.length; i++) if (x[i] !== y[i]) return false;
  return true;
}
self.addEventListener("fetch", (e) => {
  const u = new URL(e.request.url);
  if (e.request.method !== "GET" || u.origin !== self.location.origin || SKIP.some((re) => re.test(u.pathname))) return;
  const page = e.request.mode === "navigate" || PAGES.includes(u.pathname);
  e.respondWith(savedThenFresh(e, e.request, page ? SHELL : DATA));
});

async function show() {
  let title = "Laptop cluster", body = "Something changed: open the dashboard.", tag = "lb", urgent = false;
  try {
    const r = await fetch("/alerts", { cache: "no-store" });
    const d = await r.json();
    const a = d.alerts || [];
    if (a.length) {
      const crit = a.filter((x) => x.level === "critical");
      title = crit.length ? `⚠️ ${crit.length > 1 ? crit.length + " problems" : crit[0].node + ": needs you"}`
                          : `${a[0].node}: check soon`;
      body = a.map((x) => x.text).join("\n");
      tag = "lb-" + a.map((x) => x.node + x.kind).sort().join(",");
      urgent = crit.length > 0;
    } else if ((d.cleared || []).length) {
      const c = d.cleared[0];
      title = "✅ Fixed";
      body = `${c.key.split(":")[0]} is OK again.`;
      tag = "lb-clear";
    } else {
      title = "Laptop cluster";
      body = "Test notification: alerts are working.";
      tag = "lb-test";
    }
  } catch (e) {
    body = "Alert, but the scheduler couldn't be reached (is Tailscale on?). Open the dashboard.";
  }
  return self.registration.showNotification(title, {
    body, tag, renotify: true, requireInteraction: urgent,
    icon: "/pwa/icon-192.png", badge: "/pwa/icon-192.png", data: { url: "/dash" },
  });
}

self.addEventListener("push", (e) => e.waitUntil(show()));

self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  e.waitUntil((async () => {
    const all = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const c of all) if ("focus" in c) { c.navigate("/dash"); return c.focus(); }
    return self.clients.openWindow("/dash");
  })());
});
