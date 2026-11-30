/* App shell: makes the signed-in dashboard move like a phone app.
   - Taps on links and form posts load the next page in place (htmx boost): no white flash,
     the header and bottom bar stay put, a thin gold bar shows it's working.
   - Anything that isn't a dashboard page (PDFs, downloads, the TV board, sign-in) opens normally.
   - Errors show as a short note instead of a blank page; what you typed stays on screen.
   - Pull down at the top of a page to refresh it.
   - Registers the service worker (offline screen, fast start, phone alerts).
   Loaded once in <head>, right after htmx, so it is never run twice. */
(function () {
  "use strict";
  if (window.__appShell) return;
  window.__appShell = true;

  var SHELL_MARK = "data-app-shell";
  var hx = window.htmx;

  if (hx) {
    // Pages hold customer details: keep no copies of them in the browser's storage.
    // Back/forward reloads the page from the server instead.
    hx.config.historyCacheSize = 0;
    hx.config.refreshOnHistoryMiss = true;
    hx.config.scrollIntoViewOnBoost = false;
    hx.config.timeout = 45000;
    hx.config.defaultSettleDelay = 0;
  }

  // ── Per-page timers and clean-up ─────────────────────────────────────────
  // Page scripts start clocks with appInterval and register clean-up with appOnLeave;
  // both are cleared when the next page loads in place, so nothing keeps running behind it.
  var pageTimers = [];
  var leaveFns = [];
  window.appInterval = function (fn, ms) {
    var id = setInterval(fn, ms);
    pageTimers.push(id);
    return id;
  };
  window.appOnLeave = function (fn) { if (typeof fn === "function") leaveFns.push(fn); };
  function leavePage() {
    pageTimers.splice(0).forEach(function (id) { clearInterval(id); });
    leaveFns.splice(0).forEach(function (fn) { try { fn(); } catch (e) {} });
  }

  // ── Progress bar and toasts ──────────────────────────────────────────────
  var bar, barTimer;
  function progress(on) {
    if (!bar) {
      bar = document.createElement("div");
      bar.className = "app-progress";
      bar.setAttribute("aria-hidden", "true");
      document.documentElement.appendChild(bar);
    }
    clearTimeout(barTimer);
    if (on) {
      bar.classList.remove("done");
      // Quick loads never flash the bar.
      barTimer = setTimeout(function () { bar.classList.add("on"); }, 120);
    } else if (bar.classList.contains("on")) {
      bar.classList.add("done");
      barTimer = setTimeout(function () { bar.classList.remove("on", "done"); }, 260);
    }
  }

  var toastBox;
  window.appToast = function (message, tone) {
    if (!message) return;
    if (!toastBox || !document.documentElement.contains(toastBox)) {
      toastBox = document.createElement("div");
      toastBox.className = "app-toasts";
      toastBox.setAttribute("role", "status");
      toastBox.setAttribute("aria-live", "polite");
      document.documentElement.appendChild(toastBox);
    }
    var t = document.createElement("div");
    t.className = "app-toast" + (tone ? " " + tone : "");
    t.textContent = message;
    toastBox.appendChild(t);
    requestAnimationFrame(function () { t.classList.add("in"); });
    setTimeout(function () {
      t.classList.remove("in");
      setTimeout(function () { t.remove(); }, 300);
    }, tone === "bad" ? 6000 : 3200);
  };

  // ── What not to load in place ────────────────────────────────────────────
  var FULL_PAGE = /(^\/(login|logout|site|sign|board(\/?$|\/panel)|live\/overlay|preview-access|static|status|owner-setup)(\/|$))|\.(pdf|csv|xlsx?|zip|png|jpe?g|webp|heic|ics|txt)$|\/(pdf|download|export|print|csv)(\/|$)/i;

  function optOut(elt) {
    if (elt.hasAttribute("hx-boost") || elt.hasAttribute("data-hx-boost")) return;
    var skip = false;
    if (elt.tagName === "A") {
      var href = elt.getAttribute("href") || "";
      if (elt.hasAttribute("download") || elt.hasAttribute("data-no-app") || (elt.target && elt.target !== "_self")) skip = true;
      else {
        try {
          var u = new URL(href, location.href);
          if (u.origin !== location.origin || FULL_PAGE.test(u.pathname)) skip = true;
        } catch (e) { skip = true; }
      }
    } else if (elt.tagName === "FORM") {
      var action = elt.getAttribute("action") || location.pathname;
      var path = action;
      try { path = new URL(action, location.href).pathname; } catch (e) {}
      // A form with no action is sent by the page's own script (fetch), so htmx must not send it too.
      if (!elt.hasAttribute("action") || elt.hasAttribute("data-no-app") || (elt.target && elt.target !== "_self")
          || (elt.getAttribute("enctype") || "").toLowerCase() === "multipart/form-data"
          || FULL_PAGE.test(path)) skip = true;
    }
    if (skip) elt.setAttribute("hx-boost", "false");
  }

  document.addEventListener("htmx:beforeProcessNode", function (evt) {
    var elt = evt.target;
    if (elt && (elt.tagName === "A" || elt.tagName === "FORM")) optOut(elt);
  });

  // ── Ask before posting (data-confirm) ────────────────────────────────────
  // Runs before htmx sees the submit, so "Cancel" really stops it.
  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    var ask = form.getAttribute("data-confirm");
    if (!ask) return;
    if (!window.confirm(ask)) {
      event.preventDefault();
      event.stopImmediatePropagation();
      return;
    }
    // Answered once: let imperial-ui.js and htmx carry on without asking again.
    form.__appAsked = true;
  }, true);

  // ── The in-place page load ───────────────────────────────────────────────
  function isShellLoad(detail) {
    return !!(detail && (detail.boosted || detail.target === document.body));
  }
  function verbOf(detail) {
    var v = (detail.requestConfig && detail.requestConfig.verb) || "get";
    return String(v).toLowerCase();
  }
  function errorText(xhr) {
    var text = (xhr && xhr.responseText) || "";
    try {
      var j = JSON.parse(text);
      if (j && typeof j.detail === "string") return j.detail;
      if (j && typeof j.error === "string") return j.error;
    } catch (e) {}
    if (xhr && xhr.status === 403) return "Your login doesn't have access to that.";
    if (xhr && xhr.status === 404) return "That page isn't there any more.";
    if (xhr && xhr.status === 429) return "Too many tries. Wait a minute, then try again.";
    return "That didn't go through (error " + (xhr ? xhr.status : "?") + "). Nothing on this page was lost.";
  }
  function writeDocument(html) {
    document.open();
    document.write(html);
    document.close();
  }

  document.addEventListener("htmx:beforeRequest", function (evt) {
    if (!isShellLoad(evt.detail)) return;
    progress(true);
    if (typeof window.closeSidebar === "function") window.closeSidebar();
  });

  document.addEventListener("htmx:beforeSwap", function (evt) {
    var d = evt.detail;
    if (!isShellLoad(d)) return;
    var xhr = d.xhr;
    var go = xhr.getResponseHeader("X-App-Location");
    if (go && go.charAt(0) === "/" && go.charAt(1) !== "/") {
      // Saved; the server sends us to a spot on a page (like #parts). Load it in place, then scroll there.
      d.shouldSwap = false;
      window.appGo(go);
      return;
    }
    var type = (xhr.getResponseHeader("Content-Type") || "").toLowerCase();
    var html = type.indexOf("text/html") !== -1;
    var shell = html && xhr.responseText.indexOf(SHELL_MARK) !== -1;
    var url = xhr.responseURL || d.pathInfo && d.pathInfo.finalRequestPath || location.href;
    var verb = verbOf(d);

    if (shell) {
      // A dashboard page, including its own "not found" or error pages: show it in place.
      d.shouldSwap = true;
      d.isError = false;
      leavePage();
      return;
    }
    d.shouldSwap = false;
    progress(false);
    if (xhr.status >= 400 && verb !== "get" && !html) {
      // A form was refused: keep the page and what was typed, say why.
      window.appToast(errorText(xhr), "bad");
      return;
    }
    if (verb === "get") {
      // Not a dashboard page (sign-in, a PDF, the TV board): open it the normal way.
      window.location.assign(url);
    } else if (html) {
      writeDocument(xhr.responseText);
    } else {
      window.location.reload();
    }
  });

  document.addEventListener("htmx:afterSwap", function (evt) {
    if (!isShellLoad(evt.detail)) return;
    window.scrollTo(0, 0);
  });
  document.addEventListener("htmx:afterSettle", function (evt) {
    if (!isShellLoad(evt.detail)) return;
    progress(false);
    if (location.hash.length > 1) {
      var spot = document.getElementById(decodeURIComponent(location.hash.slice(1)));
      if (spot) spot.scrollIntoView();
    }
    var main = document.getElementById("app-main");
    if (main) {
      // Screen readers land on the new page, not on the link that was tapped.
      if (!main.hasAttribute("tabindex")) main.setAttribute("tabindex", "-1");
      try { main.focus({ preventScroll: true }); } catch (e) {}
    }
  });
  document.addEventListener("htmx:sendError", function (evt) {
    progress(false);
    if (!isShellLoad(evt.detail)) return;
    window.appToast(navigator.onLine === false ? "You're offline. Nothing was changed." : "Couldn't reach the shop dashboard. Try again.", "bad");
  });
  document.addEventListener("htmx:timeout", function (evt) {
    progress(false);
    if (isShellLoad(evt.detail)) window.appToast("That's taking too long. Try again.", "bad");
  });
  document.addEventListener("htmx:responseError", function (evt) {
    progress(false);
  });
  window.addEventListener("offline", function () { window.appToast("You're offline.", "bad"); });
  window.addEventListener("online", function () { window.appToast("Back online."); });

  // Load a page in place from script (rows that open their record, pull to refresh).
  window.appGo = function (url, opts) {
    opts = opts || {};
    if (!hx || !document.body.hasAttribute("hx-boost")) { window.location.assign(url); return; }
    var u;
    try { u = new URL(url, location.href); } catch (e) { window.location.assign(url); return; }
    if (u.origin !== location.origin || FULL_PAGE.test(u.pathname)) { window.location.assign(url); return; }
    var a = document.createElement("a");
    a.href = u.pathname + u.search + u.hash;
    a.style.display = "none";
    if (opts.replace) a.setAttribute("hx-replace-url", "true");
    document.body.appendChild(a);
    hx.process(a);
    a.click();
    setTimeout(function () { if (a.parentNode) a.remove(); }, 0);
  };

  // ── Pull to refresh ──────────────────────────────────────────────────────
  (function pullToRefresh() {
    if (!("ontouchstart" in window)) return;
    var startY = null, pulled = 0, pill = null, busy = false;
    var LIMIT = 72;
    function scroller() { return document.scrollingElement || document.documentElement; }
    function blocked(target) {
      // Not while a menu, dialog or a scrolled box is in the way.
      if (document.querySelector(".sidebar.open, dialog[open]")) return true;
      var el = target;
      while (el && el !== document.body) {
        if (el.scrollTop > 0) return true;
        if (el.matches && el.matches("input, textarea, select, [contenteditable], canvas, [data-no-pull]")) return true;
        el = el.parentElement;
      }
      return false;
    }
    document.addEventListener("touchstart", function (e) {
      if (busy || !document.body.hasAttribute("hx-boost") || e.touches.length !== 1) return;
      if (scroller().scrollTop > 0 || blocked(e.target)) { startY = null; return; }
      startY = e.touches[0].clientY;
      pulled = 0;
    }, { passive: true });
    document.addEventListener("touchmove", function (e) {
      if (startY === null) return;
      pulled = e.touches[0].clientY - startY;
      if (pulled <= 0 || scroller().scrollTop > 0) { pulled = 0; if (pill) pill.style.transform = ""; return; }
      if (!pill) {
        pill = document.createElement("div");
        pill.className = "app-pull";
        pill.setAttribute("aria-hidden", "true");
        pill.innerHTML = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2.4"><path d="M21 12a9 9 0 1 1-3-6.7"/><path d="M21 3v6h-6"/></svg>';
        document.documentElement.appendChild(pill);
      }
      var d = Math.min(pulled, LIMIT * 1.6);
      pill.style.transform = "translate(-50%," + (d * 0.7) + "px) rotate(" + (d * 4) + "deg)";
      pill.classList.toggle("ready", pulled >= LIMIT);
    }, { passive: true });
    document.addEventListener("touchend", function () {
      if (startY === null) return;
      var go = pulled >= LIMIT;
      startY = null;
      if (!pill) return;
      if (!go) { pill.style.transform = ""; return; }
      busy = true;
      pill.classList.add("spin");
      var done = function () {
        busy = false;
        if (pill) { pill.remove(); pill = null; }
        document.removeEventListener("htmx:afterSettle", done);
        document.removeEventListener("htmx:sendError", done);
      };
      document.addEventListener("htmx:afterSettle", done);
      document.addEventListener("htmx:sendError", done);
      setTimeout(done, 15000);
      window.appGo(location.pathname + location.search, { replace: true });
    });
  })();

  // ── Service worker ───────────────────────────────────────────────────────
  if ("serviceWorker" in navigator && window.isSecureContext) {
    window.addEventListener("load", function () {
      navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(function () {});
    });
  }

  // Installed on the home screen: mark the page so the CSS can tighten the top bar.
  var standalone = (window.matchMedia && window.matchMedia("(display-mode: standalone)").matches) || window.navigator.standalone === true;
  if (standalone) document.documentElement.classList.add("app-standalone");
})();
