/* Live updates for the open app. Load once per full page on every signed-in page.
   - Keeps one EventSource on /app/pulse, only while the page is visible (closed when hidden,
     reopened when shown), with backoff when the server can't be reached or the login ended.
   - Each event {"bell": n, "sig": "..."} updates the bell badges (.imp-bell-n in the top bar,
     .nav-count on the sidebar's Notifications link), creating or removing them as n goes from or to 0.
   - When sig changes, fires `app:changed` on <body> (detail = the event's data). The Needs-you list
     (reply-desk.js) and any element with hx-trigger="app:changed from:body" refresh at once.
   Survives htmx boosted navigation: listeners attach once and elements are looked up at event time. */
(function () {
  "use strict";
  if (window.ImpLive) return;
  var BASE_MS = 2000, MAX_MS = 300000, HEALTHY_MS = 60000;
  var source = null, timer = null, delay = BASE_MS, opened = 0, lastSig = null;
  window.ImpLive = { last: null };

  function badge(link, cls, text) {
    var el = link.querySelector("." + cls);
    if (text === null) { if (el) el.parentNode.removeChild(el); return; }
    if (!el) { el = document.createElement("span"); el.className = cls; link.appendChild(el); }
    if (el.textContent !== text) el.textContent = text;
  }

  function setBell(n) {
    document.querySelectorAll("a.imp-bell").forEach(function (link) {
      badge(link, "imp-bell-n", n > 0 ? (n < 100 ? String(n) : "99+") : null);
      link.classList.toggle("has", n > 0);
      link.setAttribute("aria-label", n > 0 ? "Notifications, " + n + " new" : "Notifications");
    });
    document.querySelectorAll('a.nav-item[href="/notifications"]').forEach(function (link) {
      badge(link, "nav-count", n > 0 ? String(n) : null);
    });
  }

  function onMessage(event) {
    var data;
    try { data = JSON.parse(event.data); } catch (e) { return; }
    if (!data || typeof data !== "object") return;
    delay = BASE_MS;
    if (typeof data.bell === "number") setBell(data.bell);
    if (lastSig !== null && data.sig !== lastSig && document.body) {
      document.body.dispatchEvent(new CustomEvent("app:changed", { detail: data, bubbles: true }));
    }
    lastSig = data.sig;
    window.ImpLive.last = data;
  }

  function close() {
    if (source) { source.close(); source = null; }
  }

  function schedule() {
    if (timer || document.hidden) return;
    var wait = delay + Math.floor(Math.random() * 1000);
    delay = Math.min(delay * 2, MAX_MS);
    timer = setTimeout(function () { timer = null; open(); }, wait);
  }

  function open() {
    if (source || document.hidden || !window.EventSource) return;
    if (timer) { clearTimeout(timer); timer = null; }
    opened = Date.now();
    source = new EventSource("/app/pulse");
    source.onmessage = onMessage;
    source.onerror = function () {
      // The server ends each stream after a few minutes (that's normal); an error soon after opening
      // means it can't be reached or the login ended, so wait longer each time.
      if (Date.now() - opened > HEALTHY_MS) delay = BASE_MS;
      close();
      schedule();
    };
  }

  document.addEventListener("visibilitychange", function () {
    if (document.hidden) {
      close();
      if (timer) { clearTimeout(timer); timer = null; }
    } else {
      delay = BASE_MS;
      open();
    }
  });
  window.addEventListener("pagehide", close);
  window.addEventListener("pageshow", function () { if (!document.hidden) open(); }); // back/forward cache
  open();
})();
