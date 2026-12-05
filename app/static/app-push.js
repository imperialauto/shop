/* Phone alerts card on Settings (#phone-alerts): turns Web Push on or off for this device and sends a test.
   Uses the service worker registered at /sw.js (scope /). Safe to load more than once and after
   boosted navigation: listeners attach once, the card is looked up when needed. Nothing here is
   shown to customers. */
(function () {
  "use strict";
  if (window.ImpPush) { window.ImpPush.init(); return; }

  function card() { return document.querySelector("[data-push-card]"); }
  function part(c, sel) { return c ? c.querySelector(sel) : null; }
  function show(c, sel, on) { var e = part(c, sel); if (e) e.style.display = on ? "" : "none"; }
  function say(c, text) { var e = part(c, "[data-push-note]"); if (e) e.textContent = text || ""; }
  function status(c, text) { var e = part(c, "[data-push-status]"); if (e) e.textContent = text; }

  function supported() {
    return "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
  }
  function iosBrowserTab() {
    var standalone = window.navigator.standalone === true ||
      (window.matchMedia && window.matchMedia("(display-mode: standalone)").matches);
    return /iPhone|iPad|iPod/.test(navigator.userAgent) && !standalone;
  }
  function keyBytes(text) {
    var padded = (text + "===".slice((text.length + 3) % 4)).replace(/-/g, "+").replace(/_/g, "/");
    var raw = window.atob(padded), out = new Uint8Array(raw.length);
    for (var i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
    return out;
  }
  function call(method, url, body) {
    var options = { method: method, credentials: "same-origin", headers: { Accept: "application/json" } };
    if (body !== undefined) {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    return fetch(url, options).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (data) {
        if (!r.ok) throw new Error(data.detail || data.error || ("The server said " + r.status + "."));
        return data;
      });
    });
  }
  function registration() {
    return navigator.serviceWorker.getRegistration("/").then(function (reg) {
      if (!reg) throw new Error("The app isn't fully installed yet. Reload the page, then try again.");
      return Promise.race([
        navigator.serviceWorker.ready,
        new Promise(function (_, fail) { setTimeout(function () { fail(new Error("The app is still starting. Try again in a moment.")); }, 8000); })
      ]);
    });
  }

  function render(c, sub) {
    var perm = window.Notification ? Notification.permission : "default";
    if (perm === "denied") {
      status(c, "Blocked");
      say(c, "Notifications are blocked for this app. Allow them in the phone's Settings, under Notifications, then come back.");
      show(c, "[data-push-on]", false); show(c, "[data-push-test]", false); show(c, "[data-push-off]", !!sub);
      return;
    }
    status(c, sub ? "On" : "Off");
    show(c, "[data-push-on]", !sub); show(c, "[data-push-test]", !!sub); show(c, "[data-push-off]", !!sub);
  }

  function refresh(c) {
    if (!supported()) {
      status(c, "Off");
      say(c, iosBrowserTab() ? "Add this app to your Home Screen and open it from there to turn alerts on."
                             : "This browser can't get phone alerts.");
      return;
    }
    navigator.serviceWorker.getRegistration("/")
      .then(function (reg) { return reg ? reg.pushManager.getSubscription() : null; })
      .then(function (sub) {
        render(c, sub);
        if (sub) call("POST", "/app/push/subscribe", sub.toJSON()).catch(function () {}); // keeps the server's copy current
      })
      .catch(function () { render(c, null); });
  }

  function turnOn(c, button) {
    if (!supported()) { refresh(c); return; }
    button.disabled = true;
    say(c, "Turning on…");
    var ask = Notification.requestPermission(); // first, while the tap still counts (iPhone needs that)
    Promise.resolve(ask)
      .then(function (perm) {
        if (perm !== "granted") throw new Error(perm === "denied"
          ? "Notifications are blocked. Allow them in the phone's Settings, under Notifications."
          : "Alerts weren't allowed. Tap Turn On again and choose Allow.");
        return Promise.all([call("GET", "/app/push/key"), registration()]);
      })
      .then(function (both) {
        var key = keyBytes(both[0].key), reg = both[1];
        var options = { userVisibleOnly: true, applicationServerKey: key };
        return reg.pushManager.getSubscription().then(function (old) {
          if (!old) return reg.pushManager.subscribe(options);
          return old.unsubscribe().then(function () { return reg.pushManager.subscribe(options); }); // the key may have changed
        });
      })
      .then(function (sub) { return call("POST", "/app/push/subscribe", sub.toJSON()).then(function () { return sub; }); })
      .then(function (sub) { render(c, sub); say(c, "Alerts are on for this device. Tap Send Test to check."); })
      .catch(function (err) { refresh(c); say(c, (err && err.message) || "Couldn't turn alerts on."); })
      .then(function () { button.disabled = false; });
  }

  function turnOff(c, button) {
    button.disabled = true;
    say(c, "Turning off…");
    navigator.serviceWorker.getRegistration("/")
      .then(function (reg) { return reg ? reg.pushManager.getSubscription() : null; })
      .then(function (sub) {
        if (!sub) return null;
        return call("POST", "/app/push/unsubscribe", { endpoint: sub.endpoint })
          .catch(function () {}) // still stop it on this device
          .then(function () { return sub.unsubscribe(); });
      })
      .then(function () { render(c, null); say(c, "Alerts are off for this device."); })
      .catch(function () { refresh(c); say(c, "Couldn't turn alerts off. Try again."); })
      .then(function () { button.disabled = false; });
  }

  function sendTest(c, button) {
    button.disabled = true;
    say(c, "Sending…");
    call("POST", "/app/push/test", {})
      .then(function (r) {
        if (r.sent) say(c, "Sent to " + r.sent + " device" + (r.sent === 1 ? "" : "s") + ". It should show in a few seconds.");
        else if (!r.devices) say(c, "No device is set up on your login. Tap Turn Off, then Turn On.");
        else say(c, "The phone's push service didn't take it. Tap Turn Off, then Turn On, and try again.");
      })
      .catch(function (err) { say(c, (err && err.message) || "Couldn't send the test."); })
      .then(function () { button.disabled = false; });
  }

  document.addEventListener("click", function (event) {
    var c = event.target.closest && event.target.closest("[data-push-card]");
    if (!c) return;
    var b;
    if ((b = event.target.closest("[data-push-on]"))) turnOn(c, b);
    else if ((b = event.target.closest("[data-push-off]"))) turnOff(c, b);
    else if ((b = event.target.closest("[data-push-test]"))) sendTest(c, b);
  });

  function init() {
    var c = card();
    if (!c || c.getAttribute("data-push-state") !== "on" || c.getAttribute("data-push-ready") === "1") return;
    c.setAttribute("data-push-ready", "1");
    refresh(c);
  }

  window.ImpPush = { init: init };
  document.addEventListener("htmx:load", init); // htmx events bubble, so this outlives a swapped <body>
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init); else init();
})();
