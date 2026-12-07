/* Shared page behavior for signed-in pages:
   - quick-reply chips fill the reply box next to them (nothing is sent)
   - "Report a problem" dialog
   - year → make → model dropdown picker that collapses once filled */
(function () {
  "use strict";

  // ── Quick replies ─────────────────────────────────────────────────────────
  document.addEventListener("click", function (event) {
    var chip = event.target.closest("[data-quick-reply]");
    if (!chip) return;
    var form = chip.closest("form");
    var box = form && form.querySelector("textarea[name='reply_text']");
    if (!box) return;
    box.value = chip.getAttribute("data-quick-reply");
    box.focus();
    box.setSelectionRange(box.value.length, box.value.length);
    form.querySelectorAll("[data-quick-reply]").forEach(function (c) { c.classList.toggle("active", c === chip); });
  });

  // ── Ask before, and lock while sending ────────────────────────────────────
  // Any form with data-confirm asks once (this used to work only on Home and Money, so the job
  // page's "text the link again" sent without asking). Any posting form then disables its submit
  // buttons so a double tap can't post twice.
  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    var ask = form.getAttribute("data-confirm");
    if (form.__appAsked) form.__appAsked = false;  // app-shell.js already asked, before htmx saw it
    else if (ask && !window.confirm(ask)) { event.preventDefault(); return; }
    if ((form.getAttribute("method") || "get").toLowerCase() !== "post" || form.hasAttribute("hx-post")) return;
    if (form.target && form.target !== "_self") return;  // opens elsewhere (a PDF); this page stays usable
    setTimeout(function () {
      var buttons = form.querySelectorAll("button[type='submit'], button:not([type]), input[type='submit']");
      buttons.forEach(function (b) { b.disabled = true; b.setAttribute("aria-busy", "true"); });
      // A download or a slow answer leaves the page in place; unlock after a while either way.
      setTimeout(function () {
        buttons.forEach(function (b) { b.disabled = false; b.removeAttribute("aria-busy"); });
      }, 8000);
    }, 0);
  });
  // Coming back with the Back button can restore a page with its buttons still locked.
  window.addEventListener("pageshow", function (event) {
    if (!event.persisted) return;
    document.querySelectorAll("button[aria-busy='true'], input[aria-busy='true']").forEach(function (b) {
      b.disabled = false;
      b.removeAttribute("aria-busy");
    });
  });

  // ── Boxes that save as they're ticked ─────────────────────────────────────
  // A form with data-autosave posts itself each time one of its boxes changes, and says Saved
  // under the boxes. Without this script the Save changes button still works. A failed save puts
  // the box back the way it was, so what's shown is always what's saved.
  function autosaveInit() {
    document.querySelectorAll("form[data-autosave]").forEach(function (form) {
      if (form.__autosaveReady) return;
      form.__autosaveReady = true;
      var button = form.querySelector("[data-autosave-button]");
      if (button) button.style.display = "none";
      var card = form.parentNode;
      var hint = card && card.querySelector("[data-autosave-hint]");
      if (hint) hint.textContent = "Each switch saves as soon as you flip it.";
    });
  }
  document.addEventListener("change", function (event) {
    var box = event.target;
    var form = box && box.closest && box.closest("form[data-autosave]");
    if (!form || box.type !== "checkbox") return;
    var note = form.querySelector("[data-autosave-note]");
    var say = function (text) { if (note) note.textContent = text; };
    var turn = (form.__autosaveTurn || 0) + 1;
    form.__autosaveTurn = turn;
    say("Saving…");
    // One save at a time, each sending the boxes as they stand then, so quick flips land in order.
    var send = function () {
      return fetch(form.action, {
        method: "POST", credentials: "same-origin", body: new FormData(form),
        headers: { Accept: "application/json" }
      });
    };
    form.__autosaveChain = (form.__autosaveChain || Promise.resolve()).catch(function () {}).then(send);
    form.__autosaveChain.then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (data) {
        if (!r.ok || !data.saved) throw new Error(data.error || "Couldn't save. Try again.");
        return data;
      });
    }).then(function () {
      if (form.__autosaveTurn === turn) say("Saved.");
    }).catch(function (err) {
      box.checked = !box.checked;
      say((err && err.message) || "Couldn't save. Try again.");
    });
  });
  document.addEventListener("htmx:load", autosaveInit);
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", autosaveInit); else autosaveInit();

  // ── Report a problem ──────────────────────────────────────────────────────
  // Delegated, so the button in the menu and the floating one both work after a page loads in place.
  document.addEventListener("click", function (event) {
    var opener = event.target.closest("#problem-fab, [data-problem-open]");
    if (opener) {
      var dialog = document.getElementById("problem-dialog");
      if (!dialog || typeof dialog.showModal !== "function") {
        // No dialog support: open the report page in a new tab so this page's form isn't lost.
        window.open("/problems?page=" + encodeURIComponent(location.pathname), "_blank", "noopener");
        return;
      }
      if (typeof window.closeSidebar === "function") window.closeSidebar();
      dialog.querySelector("[name='page']").value = location.pathname + location.search;
      dialog.showModal();
      dialog.querySelector("textarea").focus();
      return;
    }
    var close = event.target.closest("#problem-dialog [data-close]");
    if (close) document.getElementById("problem-dialog").close();
  });
  // Save without leaving the page: whatever is typed in the page's own form stays put (Fix list #130).
  document.addEventListener("submit", function (event) {
    var reportForm = event.target;
    if (!(reportForm instanceof HTMLFormElement) || !reportForm.closest("#problem-dialog")) return;
    if (!window.fetch || !window.FormData) return; // plain post still works
    event.preventDefault();
    event.stopImmediatePropagation();
    var dialog = document.getElementById("problem-dialog");
    var send = reportForm.querySelector("button:not([type='button'])");
    var note = reportForm.querySelector("[data-report-status]");
    if (!note) {
      note = document.createElement("p");
      note.setAttribute("data-report-status", "");
      note.setAttribute("role", "status");
      note.style.cssText = "margin:0; font-size:13px;";
      reportForm.insertBefore(note, send.parentNode);
    }
    send.disabled = true;
    note.textContent = "Saving…";
    fetch("/problems", { method: "POST", body: new FormData(reportForm), headers: { Accept: "application/json" }, credentials: "same-origin" })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (saved) {
        note.textContent = "Saved to the Fix list as #" + saved.id + ". Nothing on this page was changed.";
        reportForm.querySelector("textarea").value = "";
        setTimeout(function () { dialog.close(); note.textContent = ""; }, 1800);
      })
      .catch(function () { note.textContent = "Couldn't save it. Your text is still here; try again."; })
      .then(function () { send.disabled = false; });
  }, true);

  // ── Year / make / model picker ───────────────────────────────────────────
  var MAKES = ["Acura", "Audi", "BMW", "Buick", "Cadillac", "Chevrolet", "Chrysler", "Dodge", "Fiat", "Ford",
    "Freightliner", "Genesis", "GMC", "Honda", "Hino", "Hyundai", "Infiniti", "International", "Isuzu", "Jaguar",
    "Jeep", "Kenworth", "Kia", "Land Rover", "Lexus", "Lincoln", "Mack", "Mazda", "Mercedes-Benz", "Mercury",
    "Mini", "Mitsubishi", "Nissan", "Peterbilt", "Pontiac", "Porsche", "Ram", "Saturn", "Scion", "Subaru",
    "Tesla", "Toyota", "Volkswagen", "Volvo"];
  var OTHER = "__other__";

  function option(value, label, selected) {
    var o = document.createElement("option");
    o.value = value; o.textContent = label; if (selected) o.selected = true;
    return o;
  }

  function cached(key, url) {
    try { var hit = sessionStorage.getItem(key); if (hit) return Promise.resolve(JSON.parse(hit)); } catch (e) {}
    return fetch(url).then(function (r) { return r.json(); }).then(function (data) {
      try { sessionStorage.setItem(key, JSON.stringify(data)); } catch (e) {}
      return data;
    });
  }

  function setupPicker(root) {
    var year = root.querySelector("[name='year']");
    var make = root.querySelector("[name='make']");
    var model = root.querySelector("[name='model']");
    var vin = root.querySelector("[name='vin']");
    if (!year || !make || !model) return;

    // Year: a select from next year back to 1981.
    var yearSelect = year;
    if (year.tagName !== "SELECT") {
      yearSelect = document.createElement("select");
      yearSelect.className = year.className;
      yearSelect.appendChild(option("", "Year"));
      var next = new Date().getFullYear() + 1;
      for (var y = next; y >= 1981; y--) yearSelect.appendChild(option(String(y), String(y), String(y) === year.value));
      year.type = "hidden";
      year.parentNode.insertBefore(yearSelect, year);
      yearSelect.addEventListener("change", function () { year.value = yearSelect.value; onYearOrMake(); });
    } else {
      yearSelect.addEventListener("change", onYearOrMake);
    }

    function dropdownFor(input, placeholder) {
      var select = document.createElement("select");
      select.className = input.className;
      select.setAttribute("aria-label", placeholder);
      input.parentNode.insertBefore(select, input);
      input.style.display = "none";
      select.addEventListener("change", function () {
        if (select.value === OTHER) { input.style.display = ""; input.value = ""; input.focus(); }
        else { input.style.display = "none"; input.value = select.value; }
        if (input === make) onYearOrMake(); else maybeCollapse();
      });
      // Typed values never fold the section: folding on blur would move the
      // Save button out from under the user's tap.
      return select;
    }
    var makeSelect = dropdownFor(make, "Make");
    var modelSelect = dropdownFor(model, "Model");

    function fill(select, values, current, placeholder) {
      select.innerHTML = "";
      select.appendChild(option("", placeholder));
      var found = false;
      values.forEach(function (v) {
        var match = current && v.toLowerCase() === current.toLowerCase();
        if (match) found = true;
        select.appendChild(option(v, v, match));
      });
      select.appendChild(option(OTHER, "Other (type it)", Boolean(current) && !found));
      var input = select === makeSelect ? make : model;
      input.style.display = current && !found ? "" : "none";
    }

    fill(makeSelect, MAKES, make.value, "Make");
    fill(modelSelect, [], model.value, year.value && make.value ? "Loading models…" : "Pick year and make");

    function yearValue() { return yearSelect.value || year.value; }

    function onYearOrMake() {
      var y = yearValue(), m = make.value;
      if (!y || !m) { fill(modelSelect, [], model.value, "Pick year and make"); return; }
      fill(modelSelect, [], model.value, "Loading models…");
      var url = "https://vpic.nhtsa.dot.gov/api/vehicles/GetModelsForMakeYear/make/" +
        encodeURIComponent(m) + "/modelyear/" + encodeURIComponent(y) + "?format=json";
      cached("vp:" + m + ":" + y, url).then(function (data) {
        var names = (data.Results || []).map(function (r) { return r.Model_Name; })
          .filter(function (v, i, all) { return v && all.indexOf(v) === i; }).sort();
        fill(modelSelect, names, model.value, names.length ? "Model" : "No list found, type it");
      }).catch(function () { fill(modelSelect, [], model.value, "Type the model"); });
    }

    // Once year, make and model are set, fold the three boxes into one line.
    var summary = document.createElement("div");
    summary.className = "vp-summary";
    summary.hidden = true;
    var label = document.createElement("strong");
    var change = document.createElement("button");
    change.type = "button"; change.className = "qchip"; change.textContent = "Change";
    summary.appendChild(label); summary.appendChild(change);
    var fields = yearSelect.closest(".grid, .vp-grid") || yearSelect.parentNode.parentNode;
    fields.parentNode.insertBefore(summary, fields);
    change.addEventListener("click", function () { summary.hidden = true; fields.hidden = false; });

    function maybeCollapse() {
      if (yearValue() && make.value && model.value) {
        label.textContent = yearValue() + " " + make.value + " " + model.value;
        summary.hidden = false; fields.hidden = true;
      }
    }

    if (vin) {
      vin.addEventListener("input", function () {
        var raw = vin.value.trim().toUpperCase();
        if (raw.length !== 17) return;
        cached("vin:" + raw, "https://vpic.nhtsa.dot.gov/api/vehicles/decodevinvalues/" + raw + "?format=json")
          .then(function (d) {
            var v = (d.Results || [])[0] || {};
            if (v.ModelYear) { year.value = v.ModelYear; yearSelect.value = v.ModelYear; }
            if (v.Make) { make.value = v.Make.charAt(0) + v.Make.slice(1).toLowerCase(); fill(makeSelect, MAKES, make.value, "Make"); }
            if (v.Model) { model.value = v.Model; fill(modelSelect, [v.Model], v.Model, "Model"); }
            maybeCollapse();
          }).catch(function () {});
      });
    }

    if (yearValue() && make.value) onYearOrMake();
    maybeCollapse();
  }

  // Every page, including ones loaded in place, sets up its own pickers once.
  function setupAll(root) {
    var scope = root && root.querySelectorAll ? root : document;
    var found = [];
    if (scope.matches && scope.matches("[data-vehicle-picker]")) found.push(scope);
    scope.querySelectorAll("[data-vehicle-picker]").forEach(function (el) { found.push(el); });
    found.forEach(function (el) {
      if (el.__pickerReady) return;
      el.__pickerReady = true;
      setupPicker(el);
    });
  }
  if (window.htmx && window.htmx.onLoad) window.htmx.onLoad(setupAll);
  else setupAll(document);
})();
