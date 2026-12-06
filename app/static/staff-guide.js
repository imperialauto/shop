/* Julie's guided tips (app/staff_guide.py, templates/_staff_guide.html).
   Rings the real control for the current lesson step and shows a small tip card. Back and Next only move
   between tips; a lesson ticks off on the server when she does the real thing. "Hide tips for now" pauses
   the card until she opens the Guide again. Loaded once in <head>; runs again after each in-place page load. */
(function () {
  "use strict";
  if (window.__staffGuide) return;
  window.__staffGuide = true;

  var store = window.sessionStorage;
  function get(k) { try { return store.getItem(k); } catch (e) { return null; } }
  function put(k, v) { try { if (v === null) store.removeItem(k); else store.setItem(k, v); } catch (e) {} }

  function readJSON(id) {
    var el = document.getElementById(id);
    if (!el) return null;
    try { return JSON.parse(el.textContent); } catch (e) { return null; }
  }

  function visible(el) {
    return !!(el && el.getClientRects().length && getComputedStyle(el).visibility !== "hidden");
  }

  function firstShowing(selectors) {
    if (!selectors) return null;
    var list;
    try { list = document.querySelectorAll(selectors); } catch (e) { return null; }
    for (var i = 0; i < list.length; i++) if (visible(list[i])) return list[i];
    return null;
  }

  function matches(step, path) {
    try { return new RegExp(step.path).test(path); } catch (e) { return false; }
  }

  function clearRings() {
    document.querySelectorAll(".sg-ring").forEach(function (el) { el.classList.remove("sg-ring"); });
  }

  function currentLesson(data, done) {
    var chosen = get("sg-lesson");
    var lessons = data.lessons;
    for (var i = 0; i < lessons.length; i++) if (lessons[i].key === chosen && done.indexOf(chosen) < 0) return lessons[i];
    for (var j = 0; j < lessons.length; j++) if (done.indexOf(lessons[j].key) < 0) return lessons[j];
    return null;
  }

  // The step to show on this page: the stored one if it belongs here, else the nearest one that does.
  function stepFor(lesson, path) {
    var stored = parseInt(get("sg-step:" + lesson.key) || "0", 10) || 0;
    var steps = lesson.steps;
    stored = Math.max(0, Math.min(stored, steps.length - 1));
    if (matches(steps[stored], path)) return stored;
    for (var i = stored + 1; i < steps.length; i++) if (matches(steps[i], path)) return i;
    for (var k = stored - 1; k >= 0; k--) if (matches(steps[k], path)) return k;
    return -1;
  }

  function renderList(data, done, current) {
    var list = document.getElementById("sg-list");
    if (!list) return;
    list.innerHTML = "";
    data.lessons.forEach(function (lesson) {
      var li = document.createElement("li");
      var isDone = done.indexOf(lesson.key) >= 0;
      var isCurrent = current && current.key === lesson.key;
      li.className = "sg-item" + (isDone ? " done" : "") + (isCurrent ? " current" : "");
      var mark = document.createElement("span");
      mark.className = "sg-mark";
      mark.setAttribute("aria-hidden", "true");
      mark.textContent = isDone ? "✓" : (isCurrent ? "●" : "○");
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "sg-pick";
      btn.setAttribute("data-lesson", lesson.key);
      var title = document.createElement("strong");
      title.textContent = lesson.title;
      var when = document.createElement("span");
      when.textContent = isDone ? "Done" : "Done when " + lesson.done_when;
      btn.appendChild(title);
      btn.appendChild(when);
      li.appendChild(mark);
      li.appendChild(btn);
      list.appendChild(li);
    });
  }

  function warnings(data) {
    (data.warn || []).forEach(function (sel) {
      var found;
      try { found = document.querySelectorAll(sel); } catch (e) { return; }
      found.forEach(function (btn) {
        if (btn.getAttribute("data-sg-warned")) return;
        btn.setAttribute("data-sg-warned", "1");
        var note = document.createElement("span");
        note.className = "sg-warn";
        note.textContent = "Ask Jae first";
        btn.insertAdjacentElement("afterend", note);
      });
    });
  }

  function setup() {
    var data = readJSON("sg-data");
    var state = readJSON("sg-state");
    var tip = document.getElementById("sg-tip");
    var panel = document.getElementById("sg-panel");
    clearRings();
    if (!data || !state || !tip || !panel) return;
    var done = state.done || [];
    var path = location.pathname;
    var lesson = currentLesson(data, done);
    renderList(data, done, lesson);
    warnings(data);

    var head = document.getElementById("sg-tip-head");
    var text = document.getElementById("sg-tip-text");
    var back = document.getElementById("sg-back");
    var next = document.getElementById("sg-next");
    var go = document.getElementById("sg-go");

    var cur = -1;

    function show() {
      clearRings();
      if (!lesson || get("sg-paused") === "1") { tip.hidden = true; return; }
      var idx = cur = stepFor(lesson, path);
      tip.hidden = false;
      if (idx < 0) {
        head.textContent = lesson.title;
        text.textContent = lesson.start;
        back.hidden = true;
        next.hidden = true;
        go.hidden = false;
        go.textContent = "Take me there";
        go.setAttribute("href", lesson.start_href);
        tip.setAttribute("data-step", "start");
        return;
      }
      var step = lesson.steps[idx];
      put("sg-step:" + lesson.key, String(idx));
      head.textContent = lesson.title + " · step " + (idx + 1) + " of " + lesson.steps.length;
      text.textContent = step.text;
      go.hidden = true;
      back.hidden = false;
      next.hidden = false;
      back.disabled = idx === 0;
      next.textContent = idx === lesson.steps.length - 1 ? "Got it" : "Next";
      tip.setAttribute("data-step", String(idx + 1));
      var target = firstShowing(step.sel);
      if (target) {
        target.classList.add("sg-ring");
        var box = target.getBoundingClientRect();
        if (box.top < 60 || box.bottom > window.innerHeight - 200) {
          target.scrollIntoView({ block: "center", behavior: "smooth" });
        }
      }
    }

    back.onclick = function () { if (cur > 0) showAt(cur - 1); };
    next.onclick = function () {
      if (cur >= lesson.steps.length - 1) { put("sg-paused", "1"); show(); return; }
      showAt(cur + 1);
    };
    document.getElementById("sg-hide").onclick = function () { put("sg-paused", "1"); show(); };

    // Back and Next may land on a tip for another page: the tip still shows, with no ring.
    function showAt(idx) {
      cur = idx;
      put("sg-step:" + lesson.key, String(idx));
      var step = lesson.steps[idx];
      clearRings();
      head.textContent = lesson.title + " · step " + (idx + 1) + " of " + lesson.steps.length;
      text.textContent = step.text;
      back.disabled = idx === 0;
      next.textContent = idx === lesson.steps.length - 1 ? "Got it" : "Next";
      tip.setAttribute("data-step", String(idx + 1));
      if (matches(step, location.pathname)) {
        var target = firstShowing(step.sel);
        if (target) {
          target.classList.add("sg-ring");
          target.scrollIntoView({ block: "center", behavior: "smooth" });
        }
      }
    }

    panel.onclick = function (evt) {
      var pick = evt.target.closest ? evt.target.closest("[data-lesson]") : null;
      if (pick) {
        var key = pick.getAttribute("data-lesson");
        put("sg-lesson", key);
        put("sg-step:" + key, "0");
        put("sg-paused", null);
        panel.hidden = true;
        lesson = currentLesson(data, done);
        renderList(data, done, lesson);
        show();
      }
      if (evt.target.closest && evt.target.closest("[data-guide-close]")) panel.hidden = true;
    };
    document.querySelectorAll("[data-guide-open]").forEach(function (btn) {
      btn.onclick = function () {
        put("sg-paused", null);
        panel.hidden = !panel.hidden;
        show();
      };
    });
    show();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", setup);
  else setup();
  document.addEventListener("htmx:afterSettle", setup);
})();
