/* Imperial Operations service worker.
   - Pages are never cached: they hold customer details and must always be fresh.
   - Shared files under /static/ are kept so the app opens fast, and refreshed in the background.
   - With no connection, a page visit shows the small offline screen.
   - Phone alerts (Web Push) show here; tapping one opens the page it names. */
"use strict";

var VERSION = "imperial-app-v1";
var STATIC_CACHE = VERSION + "-static";
var OFFLINE_URL = "/offline";
var PRECACHE = [
  OFFLINE_URL,
  "/static/icons/icon-192.png",
  "/static/icons/apple-touch-icon.png",
  "/static/brand/swoosh-gold.png"
];

self.addEventListener("install", function (event) {
  event.waitUntil(
    caches.open(STATIC_CACHE).then(function (cache) {
      // One missing file must not stop the rest from being kept.
      return Promise.all(PRECACHE.map(function (url) {
        return cache.add(new Request(url, { credentials: "same-origin" })).catch(function () {});
      }));
    }).then(function () { return self.skipWaiting(); })
  );
});

self.addEventListener("activate", function (event) {
  event.waitUntil(
    caches.keys().then(function (keys) {
      return Promise.all(keys.filter(function (k) { return k.indexOf(VERSION) !== 0; })
        .map(function (k) { return caches.delete(k); }));
    }).then(function () { return self.clients.claim(); })
  );
});

function isStatic(url) {
  return url.origin === self.location.origin && url.pathname.indexOf("/static/") === 0
    && url.pathname.indexOf("/static/uploads") !== 0;
}

self.addEventListener("fetch", function (event) {
  var req = event.request;
  if (req.method !== "GET") return;
  var url = new URL(req.url);

  if (req.mode === "navigate") {
    // Always the network; only when that fails, the offline screen.
    event.respondWith(fetch(req).catch(function () {
      return caches.match(OFFLINE_URL).then(function (hit) {
        return hit || new Response("You're offline.", { status: 503, headers: { "Content-Type": "text/plain" } });
      });
    }));
    return;
  }

  if (isStatic(url)) {
    // Kept copy right away, fresh copy saved for next time.
    event.respondWith(caches.open(STATIC_CACHE).then(function (cache) {
      return cache.match(req).then(function (hit) {
        var fresh = fetch(req).then(function (res) {
          if (res && res.ok && res.type === "basic") cache.put(req, res.clone());
          return res;
        }).catch(function () { return hit; });
        return hit || fresh;
      });
    }));
  }
  // Everything else (pages, data, uploads) goes straight to the network, untouched.
});

// ── Phone alerts ───────────────────────────────────────────────────────────
// Payload: {"title", "body", "url", "tag"}
self.addEventListener("push", function (event) {
  var data = {};
  try { data = event.data ? event.data.json() : {}; } catch (e) { data = { body: event.data ? event.data.text() : "" }; }
  var title = data.title || "Imperial";
  var options = {
    body: data.body || "",
    tag: data.tag || undefined,
    renotify: !!data.tag,
    icon: "/static/icons/icon-192.png",
    badge: "/static/icons/icon-192.png",
    data: { url: data.url || "/notifications" }
  };
  event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener("notificationclick", function (event) {
  event.notification.close();
  var target = "/notifications";
  try {
    var u = new URL((event.notification.data && event.notification.data.url) || "/notifications", self.location.origin);
    if (u.origin === self.location.origin) target = u.pathname + u.search + u.hash;  // never another site
  } catch (e) {}
  event.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then(function (list) {
    for (var i = 0; i < list.length; i++) {
      var c = list[i];
      if (new URL(c.url).origin === self.location.origin && "focus" in c) {
        return c.focus().then(function (client) { return client.navigate ? client.navigate(target) : null; });
      }
    }
    return self.clients.openWindow(target);
  }));
});
