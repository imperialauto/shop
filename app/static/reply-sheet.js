/* Reply sheet (/dashboard/inbox?reply=<id>), the screen a phone alert for a customer text opens.
   - Close (X, the dimmed page behind, or Esc) takes the sheet away and leaves the Needs-you list.
   - "Job link" adds the job's customer link to the end of the reply. Quick replies, Dictate and
     Clean up are the same ones the Needs-you rows use (imperial-ui.js, reply-desk.js).
   - Send and "Done, no reply" post to /dispatch/<id>/decide. If the server refuses (someone already
     answered, or a newer text came in), the reason shows on the sheet and the typed reply stays.
   - While it's open it checks the item every 20 s and when the live pulse fires, and says so if
     someone else answered or the customer texted again. It never reloads over typed words.
   Nothing here sends a text by itself. */
(function () {
  "use strict";
  var CHECK_MS = 20000;

  function sheet() { return document.querySelector("[data-sheet]"); }

  function close() {
    var s = sheet();
    if (!s) return false;
    document.querySelectorAll("[data-sheet], .rs-scrim").forEach(function (el) { el.parentNode.removeChild(el); });
    if (window.history && history.replaceState) history.replaceState(history.state, "", "/dashboard/inbox");
    return true;
  }

  function live(text, button) {
    var s = sheet();
    var note = s && s.querySelector("[data-sheet-live]");
    if (!note) return;
    note.textContent = text + " ";
    if (button) note.appendChild(button);
    note.hidden = false;
  }

  function reloadButton(label) {
    var b = document.createElement("button");
    b.type = "button";
    b.className = "rs-chip";
    b.textContent = label;
    b.addEventListener("click", function () { location.reload(); });
    return b;
  }

  function check() {
    var s = sheet();
    if (!s || s.getAttribute("data-open") !== "1" || document.hidden || !window.fetch) return;
    fetch(s.getAttribute("data-state-url"), { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (state) {
        if (!sheet() || sheet() !== s) return;
        if (!state.open) {
          s.setAttribute("data-open", "0");
          var send = s.querySelector(".rs-send");
          if (send) send.disabled = true;
          live((state.answeredBy || "Someone") + " already answered this. Your reply was not sent.", reloadButton("See what was sent"));
        } else if (state.messageId !== s.getAttribute("data-message-id")) {
          s.setAttribute("data-message-id", state.messageId);
          live("They texted again. Your words are kept, but Send will ask you to read the new text first.", reloadButton("Load the new text"));
        }
      })
      .catch(function () { /* keep what's on screen; try again next round */ });
  }

  if (!window.ImpReplySheet) {
    window.ImpReplySheet = true;

    document.addEventListener("click", function (event) {
      var closer = event.target.closest("[data-sheet-close]");
      if (closer && sheet()) {
        if (close()) event.preventDefault();
        return;
      }
      var chip = event.target.closest("[data-insert]");
      if (!chip) return;
      var box = chip.closest("form") && chip.closest("form").querySelector("textarea[name='reply_text']");
      if (!box) return;
      var add = chip.getAttribute("data-insert");
      if (box.value.indexOf(add) === -1) {
        var text = box.value.replace(/\s+$/, "");
        var sign = text.match(/\n(-\s?\S.*)$/);  // keep the sign-off last: "- Jae"
        if (sign) box.value = text.slice(0, sign.index) + "\n" + add + sign[0];
        else box.value = (text ? text + "\n" : "") + add;
      }
      chip.classList.add("active");
      box.focus();
    });

    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && sheet() && !event.target.matches("textarea, input")) close();
    });

    document.addEventListener("submit", function (event) {
      var form = event.target;
      if (!(form instanceof HTMLFormElement) || !form.hasAttribute("data-sheet-form") || !window.fetch || !window.FormData) return;
      event.preventDefault();
      var submitter = event.submitter;
      var body = new FormData(form);
      if (submitter && submitter.name) body.append(submitter.name, submitter.value);
      var error = form.querySelector("[data-sheet-error]");
      var buttons = form.querySelectorAll("button");
      buttons.forEach(function (b) { b.disabled = true; });
      if (error) error.hidden = true;
      fetch(form.action, { method: "POST", body: body, credentials: "same-origin", headers: { Accept: "application/json" } })
        .then(function (r) {
          if (r.ok) { location.replace(r.url); return null; }
          return r.json().catch(function () { return {}; }).then(function (data) {
            throw new Error(data.detail || "That didn't go through. Nothing was sent. Try again.");
          });
        })
        .catch(function (problem) {
          setTimeout(function () { buttons.forEach(function (b) { b.disabled = false; }); }, 0);
          if (error) {
            error.textContent = (problem && problem.message && problem.message !== "Failed to fetch")
              ? problem.message : "No connection. Nothing was sent. Try again.";
            error.hidden = false;
          }
          check();
        });
    });

    document.addEventListener("app:changed", check);
    document.addEventListener("visibilitychange", function () { if (!document.hidden) check(); });
    setInterval(check, CHECK_MS);
  }

})();
