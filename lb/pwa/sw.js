// lb dashboard service worker: phone alerts.
// Pushes arrive with no payload (the push service learns nothing). On each one,
// fetch /alerts from the scheduler over the tailnet and show what is wrong.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));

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
