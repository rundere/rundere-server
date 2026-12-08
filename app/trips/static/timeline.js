/* The trip timeline's proposals (SPEC-8 §16.4, D-252/D-253): the proposals
   bar, the Undo toast and Move to…. Moves and locks are plain htmx posts that
   answer with the timeline's new body (_timeline.html); this file only adds
   what htmx can't say in attributes. No inline script: the CSP is
   script-src 'self' (YONDER-303). Dragging comes in timeline-drag.js. */
(function () {
  "use strict";
  if (!window.Rundere) return;

  // "3 proposed changes ↓" walks through the proposals in timeline order.
  var nextIdx = 0;
  Rundere.action("tl-next-proposal", function (btn) {
    var ids = [];
    try { ids = JSON.parse(btn.getAttribute("data-ids") || "[]"); } catch (e) {}
    if (!ids.length) return;
    var el = document.getElementById("act-" + ids[nextIdx % ids.length]);
    nextIdx += 1;
    if (!el) return;
    var grp = el.closest("details.bp-group");
    if (grp) grp.open = true;
    el.scrollIntoView({ behavior: "smooth", block: "center" });
    el.classList.add("is-flash");
    setTimeout(function () { el.classList.remove("is-flash"); }, 1200);
  });

  // "4 unscheduled ↓": on a wide screen the tray is a side panel already in
  // view, so it just scrolls there; on a phone it opens as a bottom sheet
  // (§16.4), and dragging an item out of it closes it (timeline-drag.js).
  var narrow = window.matchMedia ? window.matchMedia("(max-width: 1099px)") : null;
  Rundere.action("tl-to-unscheduled", function (a, e) {
    var tray = document.getElementById("tl-tray");
    var grp = document.getElementById("tl-unscheduled");
    if (!tray && !grp) return;
    e.preventDefault();
    if (grp && grp.tagName === "DETAILS") grp.open = true;
    if (tray && narrow && narrow.matches) { tray.classList.add("is-sheet"); return; }
    (tray || grp).scrollIntoView({ behavior: "smooth", block: "start" });
  });
  Rundere.action("tl-tray-close", function () {
    var tray = document.getElementById("tl-tray");
    if (tray) tray.classList.remove("is-sheet");
  });

  // The padlock sits in the card's row (a <summary>): its click locks, it
  // mustn't also open or close the card. htmx has already sent the post from
  // the button's own listener by the time the click reaches the document.
  document.addEventListener("click", function (e) {
    if (e.target.closest && e.target.closest("summary .yn-lock-btn")) e.preventDefault();
  });

  // Undo is offered for ten seconds after a lock (§16.3), then the toast goes.
  Rundere.onLoad("[data-autohide]", function (el) {
    var ms = parseInt(el.getAttribute("data-autohide"), 10) || 10000;
    setTimeout(function () { if (el.parentNode) el.parentNode.removeChild(el); }, ms);
  });

  // A move or lock answered: close Move to… if it was open. The routes send
  // HX-Trigger: rundere:timeline, which bubbles from the element that asked.
  // Costs count only firm items (§16.1), so a lock or unlock can change them:
  // redraw the Costs tab in place, on the sub-tab it was showing. (The Map
  // listens for the same event, in trip_map.js.) A viewer has no Costs tab.
  document.addEventListener("rundere:timeline", function () {
    var root = document.getElementById("modal-root");
    if (root && root.querySelector(".yn-move-form")) root.innerHTML = "";
    var costs = document.getElementById("costs-section");
    var tb = document.getElementById("timeline-body");
    if (costs && tb && window.htmx) {
      var sub = costs.getAttribute("data-sub") || "";
      htmx.ajax("GET", "/trips/" + tb.getAttribute("data-trip") + "/costs" +
                (sub ? "?sub=" + encodeURIComponent(sub) : ""),
                { target: "#costs-section", swap: "outerHTML" });
    }
  });

  // Move to… : Unscheduled has no time; a firm item asks first, because it is
  // unlocked as well as unscheduled (the two-click shortcut, §16.3).
  Rundere.action("tl-move-day", function (sel) {
    var form = sel.closest("form"), off = sel.value === "unscheduled";
    var time = form && form.querySelector(".yn-move-time");
    if (time) time.hidden = off;
  });
  Rundere.onLoad(".yn-move-form", function (form) {
    var sel = form.querySelector("select[name=day]");
    var time = form.querySelector(".yn-move-time");
    if (sel && time) time.hidden = sel.value === "unscheduled";
  });
  // Capture phase, so a Cancel stops it before htmx sends the form.
  document.addEventListener("submit", function (e) {
    var form = e.target;
    if (!form.classList || !form.classList.contains("yn-move-form")) return;
    var sel = form.querySelector("select[name=day]");
    if (sel && sel.value === "unscheduled" && form.querySelector(".yn-move-unlock")
        && !window.confirm("Unlock and unschedule? It stops counting towards planning.")) {
      e.preventDefault();
      e.stopImmediatePropagation();
    }
  }, true);
})();
