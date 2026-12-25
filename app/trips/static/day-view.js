/* The day view (SPEC-8 §16.7, D-261, YONDER-418): one day of the timeline as
   an hour grid, in a dialog (_day_view.html). Dragging a block up or down
   proposes the time it lands on, snapped to the grid's step, by posting to
   …/move with same_day: the server refuses another day, so the grid can't
   change it. Like the timeline's own drag (timeline-drag.js): pointer events,
   no dependency, a mouse drags at once, touch after a long press (about
   300 ms) so a swipe still scrolls the grid, and Escape cancels.

   Every step answers with the timeline's body (#timeline-body) and fires
   rundere:timeline; the grid then asks for itself again, keeping its scroll.
   Times come from the minutes the server put on each block, never from Date,
   because they're local wall-clock times with no zone. */
(function () {
  "use strict";
  var LONG_PRESS = 300, SLOP = 6;

  var pending = null;   // {block, y, touch, timer} before a drag starts
  var drag = null;      // the drag in progress
  var keepScroll = null;
  var justEnded = false;
  var failed = "";      // why the last step was refused, shown once the grid redraws
  var EDGE = 40;        // px from the grid's top or bottom where a drag scrolls it

  function view() { return document.getElementById("dayview"); }
  function scroller() { var v = view(); return v && v.querySelector(".yn-dv-scroll"); }

  // Pixels per minute, from the hour rows as drawn (CSS sets their height).
  function perMinute() {
    var hour = view() && view().querySelector(".yn-dv-hour");
    return hour ? hour.getBoundingClientRect().height / 60 : 0.8;
  }
  function pad(n) { return (n < 10 ? "0" : "") + n; }
  function hhmm(mins) { return pad(Math.floor(mins / 60)) + ":" + pad(mins % 60); }
  function label(mins) {
    var h = Math.floor(mins / 60), m = mins % 60;
    return (h % 12 || 12) + ":" + pad(m) + " " + (h < 12 ? "AM" : "PM");
  }

  // Open at the first item (or the day start), an hour above it; after a
  // redraw, where it was.
  if (window.Rundere) {
    Rundere.onLoad("#dayview", function (v) {
      var s = v.querySelector(".yn-dv-scroll");
      if (!s) return;
      s.scrollTop = keepScroll !== null ? keepScroll
        : (parseInt(v.getAttribute("data-scroll"), 10) || 0) * perMinute();
      keepScroll = null;
      if (failed) {
        var p = document.createElement("p");
        p.className = "yn-dv-error";
        p.setAttribute("role", "alert");
        p.textContent = failed;
        s.parentNode.insertBefore(p, s);
        failed = "";
      }
    });
  }

  function redraw() {
    var v = view();
    if (!v || !window.htmx) return;
    var s = scroller();
    keepScroll = s ? s.scrollTop : null;
    htmx.ajax("GET", "/trips/" + v.getAttribute("data-trip") + "/day/" + v.getAttribute("data-day"),
              { target: "#modal-root", swap: "innerHTML" });
  }
  // `failed`: another server didn't make the change, and the timeline says why behind this.
  document.addEventListener("rundere:timeline", function (e) {
    if (e.detail && e.detail.failed) failed = e.detail.failed;
    redraw();
  });

  // A step the server refused (409: someone moved the item to another day
  // since the grid was drawn; 403; 404) sends no rundere:timeline, so the
  // grid would keep showing the drop. Redraw it as it really is, and say why.
  document.addEventListener("htmx:responseError", function (e) {
    var xhr = e.detail && e.detail.xhr;
    if (!view() || !xhr || !/\/trips\/[^/]+\/(activity|lock)/.test(e.detail.pathInfo &&
        e.detail.pathInfo.requestPath || "")) return;
    var why = "";
    try { why = JSON.parse(xhr.responseText).detail || ""; } catch (err) {}
    why = typeof why === "string" && why ? why.replace(/[.\s]*$/, ".") : "it was refused.";
    failed = "That didn't work: " + why + " The grid shows the day as it is now.";
    redraw();
  });

  // The Day view button sits in a day's header (a <summary>): its click opens
  // the grid and mustn't also fold the day. htmx has sent its request already.
  document.addEventListener("click", function (e) {
    if (e.target.closest && e.target.closest("summary .yn-dv-open")) e.preventDefault();
    if (justEnded) { e.preventDefault(); e.stopPropagation(); }
  }, true);

  // ---------------------------------------------------------------- dragging
  function movableFrom(target) {
    var v = view();
    if (!v || !v.hasAttribute("data-drag") || !target.closest) return null;
    if (target.closest("button, a, input")) return null;
    return target.closest(".yn-dv-block[data-movable]");
  }

  function start(p) {
    var b = p.block, step = parseInt(view().getAttribute("data-snap"), 10) || 15;
    var sc = scroller();
    drag = { block: b, y0: p.y, y: p.y, s0: sc ? sc.scrollTop : 0,
             top: parseInt(b.getAttribute("data-top"), 10) || 0,
             len: parseInt(b.getAttribute("data-len"), 10) || 60, step: step,
             time: b.querySelector(".yn-dv-time"), was: null, at: null };
    drag.was = drag.time ? Array.from(drag.time.childNodes) : [];
    drag.at = drag.top;
    b.classList.add("is-dragging");
    view().classList.add("is-dragging");
  }

  function move(y) {
    var d = drag, ppm = perMinute(), sc = scroller();
    d.y = y;
    // The grid may have scrolled under the pointer since the drag began.
    var mins = d.top + (y - d.y0 + (sc ? sc.scrollTop - d.s0 : 0)) / ppm;
    mins = Math.round(mins / d.step) * d.step;
    mins = Math.max(0, Math.min(24 * 60 - d.step, mins));   // the start stays on this day
    d.at = mins;
    d.block.style.setProperty("--top", mins);
    if (d.time) d.time.textContent = label(mins);
    d.block.setAttribute("aria-label", d.block.getAttribute("data-title") + ", " + label(mins));
    autoscroll(y);
  }

  // Near the grid's top or bottom edge, scroll it, so an item can go to any
  // hour of the day and not only the ones on screen.
  var scrollTimer = null;
  function autoscroll(y) {
    var sc = scroller();
    clearInterval(scrollTimer); scrollTimer = null;
    if (!sc || !drag) return;
    var r = sc.getBoundingClientRect();
    var step = y < r.top + EDGE ? -8 : y > r.bottom - EDGE ? 8 : 0;
    if (!step) return;
    scrollTimer = setInterval(function () {
      if (!drag) { clearInterval(scrollTimer); scrollTimer = null; return; }
      var before = sc.scrollTop;
      sc.scrollTop += step;
      if (sc.scrollTop === before) { clearInterval(scrollTimer); scrollTimer = null; return; }
      move(drag.y);
    }, 16);
  }

  function end(commit) {
    if (!drag) return;
    var d = drag;
    drag = null;
    clearInterval(scrollTimer); scrollTimer = null;
    justEnded = true;
    setTimeout(function () { justEnded = false; }, 0);
    d.block.classList.remove("is-dragging");
    var v = view();
    if (v) v.classList.remove("is-dragging");
    if (!commit || d.at === d.top || !window.htmx) {
      d.block.style.setProperty("--top", d.top);          // put it back
      if (d.time) d.time.replaceChildren.apply(d.time, d.was);
      return;
    }
    var values = { day: v.getAttribute("data-day"), time: hhmm(d.at), same_day: "1" };
    // Another server's trip (SPEC-14 §9): which version of the item was dragged.
    if (d.block.hasAttribute("data-version")) values.version = d.block.getAttribute("data-version");
    htmx.ajax("POST", "/trips/" + v.getAttribute("data-trip") + "/activity/" +
              d.block.getAttribute("data-id") + "/move",
              { target: "#timeline-body", swap: "outerHTML", values: values });
  }

  function cancelPending() {
    if (pending) { clearTimeout(pending.timer); pending = null; }
  }

  document.addEventListener("pointerdown", function (e) {
    if (drag || e.button > 0) return;
    var block = movableFrom(e.target);
    if (!block) return;
    if (e.pointerType === "mouse") {
      e.preventDefault();                                 // no text selection
      pending = { block: block, y: e.clientY, touch: false, timer: null };
      return;
    }
    pending = { block: block, y: e.clientY, touch: true, timer: setTimeout(function () {
      if (pending) { start(pending); pending = null; }
    }, LONG_PRESS) };
  });

  document.addEventListener("pointermove", function (e) {
    if (drag) { e.preventDefault(); move(e.clientY); return; }
    if (!pending || Math.abs(e.clientY - pending.y) <= SLOP) return;
    if (pending.touch) { cancelPending(); return; }       // a swipe: let the grid scroll
    start(pending);
    pending = null;
    move(e.clientY);
  });

  document.addEventListener("touchmove", function (e) {
    if (drag) e.preventDefault();
  }, { passive: false });

  document.addEventListener("pointerup", function () {
    if (drag) { pending = null; end(true); return; }
    cancelPending();
  });
  document.addEventListener("pointercancel", function () { cancelPending(); end(false); });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape" && drag) { e.stopPropagation(); end(false); }
  }, true);
  document.addEventListener("contextmenu", function (e) {
    if (drag || pending) e.preventDefault();
  });
})();
