/* Drag and drop on the trip timeline (SPEC-8 §16.3/§16.4, YONDER-209, D-253).
   Dragging writes a PROPOSAL, never a firm time: the drop posts the same
   placement Move to… does (a day, plus the item it lands before or after) and
   the server turns it into a time by the §16.3 rules (proposals.place). The
   readout below works the time out the same way, so it shows what the drop
   will give before you let go.

   Pointer events, no dependency. A mouse drags straight from the ⠿ handle; on
   touch a long press (about 300 ms) on the item's row starts it, so a swipe
   still scrolls the page. Escape cancels. The timeline (#timeline-body) is
   redrawn by htmx after each drop, so everything here is delegated. Only a
   timeline marked data-drag (the trip's editors, never a viewer or a demo
   server) has movable items at all. */
(function () {
  "use strict";
  var LONG_PRESS = 300, SLOP = 8, EDGE = 60;

  var pending = null;   // {card, x, y, timer, touch} before a drag starts
  var drag = null;      // the drag in progress
  var scrollTimer = null;
  var justEnded = false; // swallow the click a drag's pointerup produces

  function body() { return document.getElementById("timeline-body"); }

  function movableFrom(target) {
    var tb = body();
    if (!tb || !tb.hasAttribute("data-drag") || !target.closest) return null;
    var card = target.closest(".bp-act[data-movable]");
    return card && tb.contains(card) ? card : null;
  }

  // ---------------------------------------------------------------- times (§16.3)
  function pad(n) { return (n < 10 ? "0" : "") + n; }
  function minutesOf(hhmm) {
    var m = /^(\d{2}):(\d{2})$/.exec(hhmm || "");
    return m ? parseInt(m[1], 10) * 60 + parseInt(m[2], 10) : 8 * 60;
  }
  function label(mins) {
    var h = Math.floor(mins / 60), m = mins % 60;
    return (h % 12 || 12) + ":" + pad(m) + " " + (h < 12 ? "AM" : "PM");
  }
  // A neighbour's start on `day`, in minutes; a date-only start, or one on
  // another day, counts as the day start, as on the server.
  function anchor(card, day, dayStart) {
    var s = (card && card.getAttribute("data-start")) || "";
    if (s.length === 16 && s.slice(0, 10) === day) return minutesOf(s.slice(11));
    return dayStart;
  }
  function clamp(mins) { return Math.max(0, Math.min(23 * 60 + 59, mins)); }

  // What a drop here would do: {day, after|before, mins, text} or null.
  function placement(x, y) {
    var el = document.elementFromPoint(x, y);
    if (!el || !el.closest) return null;
    var tb = body(), dayStart = minutesOf(tb.getAttribute("data-day-start"));
    var zone = el.closest("[data-drop]");
    if (!zone || !tb.contains(zone)) return null;
    if (zone.getAttribute("data-drop") === "unscheduled") {
      if (!drag.card.hasAttribute("data-start") || !drag.card.getAttribute("data-start")) {
        return null;                                     // already unscheduled
      }
      return { zone: zone, unscheduled: true, text: drag.firm ? "Unlock and unschedule" : "Unscheduled" };
    }
    var day = zone.getAttribute("data-day");
    if (!day) return null;
    var cards = Array.prototype.filter.call(zone.querySelectorAll(".bp-act[data-id]"), function (c) {
      return c !== drag.card;
    });
    var over = el.closest(".bp-act[data-id]");
    if (over === drag.card) return null;                 // dropped where it is
    var name = function (c) { return c.getAttribute("data-title") || "the item"; };
    if (over && cards.indexOf(over) >= 0) {
      var r = over.getBoundingClientRect(), before = y < r.top + r.height / 2;
      var mins = clamp(anchor(over, day, dayStart) + (before ? -60 : 60));
      return { zone: zone, day: day, over: over, before: before, mins: mins,
               text: label(mins) + (before ? ", before " : ", after ") + name(over) };
    }
    if (!cards.length) {
      return { zone: zone, day: day, mins: dayStart, text: label(dayStart) + ", your day start" };
    }
    // Onto the day but not over an item: after its last timed item (Move to…'s rule).
    var timed = cards.filter(function (c) {
      var s = c.getAttribute("data-start") || "";
      return s.length === 16 && s.slice(0, 10) === day;
    });
    var last = timed[timed.length - 1];
    var m2 = last ? clamp(anchor(last, day, dayStart) + 60) : dayStart;
    return { zone: zone, day: day, mins: m2,
             text: label(m2) + (last ? ", after " + name(last) : ", your day start") };
  }

  // ---------------------------------------------------------------- the drag
  function start(card, x, y) {
    var row = card.querySelector("summary") || card;
    var r = row.getBoundingClientRect();
    var ghost = row.cloneNode(true);
    ghost.className += " yn-drag-ghost";
    ghost.removeAttribute("id");
    ghost.style.width = r.width + "px";
    var readout = document.createElement("div");
    readout.className = "yn-drag-readout";
    readout.setAttribute("role", "status");
    ghost.appendChild(readout);
    document.body.appendChild(ghost);
    var line = document.createElement("div");
    line.className = "yn-drop-line";
    line.hidden = true;
    document.body.appendChild(line);
    drag = { card: card, ghost: ghost, line: line, readout: readout, dx: x - r.left, dy: y - r.top,
             firm: card.hasAttribute("data-firm"), place: null, x: x, y: y };
    card.classList.add("is-drag-source");
    document.documentElement.classList.add("yn-dragging");
    // A phone's Unscheduled sheet would hide the days: close it, so the item
    // can be dragged up out of it onto a day (§16.4).
    var tray = document.getElementById("tl-tray");
    if (tray) tray.classList.remove("is-sheet");
    if (navigator.vibrate && pending && pending.touch) { try { navigator.vibrate(10); } catch (e) {} }
    move(x, y);
  }

  function move(x, y) {
    drag.x = x; drag.y = y;
    drag.ghost.style.transform = "translate(" + (x - drag.dx) + "px," + (y - drag.dy) + "px)";
    var p = placement(x, y);
    drag.place = p;
    document.querySelectorAll(".yn-drop-target").forEach(function (z) {
      if (!p || z !== p.zone) z.classList.remove("yn-drop-target");
    });
    if (p) p.zone.classList.add("yn-drop-target");
    drag.readout.textContent = p ? p.text : "Drop on a day";
    if (p && p.over) {
      var r = p.over.getBoundingClientRect();
      drag.line.hidden = false;
      drag.line.style.left = r.left + "px";
      drag.line.style.width = r.width + "px";
      drag.line.style.top = (p.before ? r.top : r.bottom) - 1 + "px";
    } else {
      drag.line.hidden = true;
    }
    autoscroll(y);
  }

  // Near the top or bottom of the window, keep scrolling while held there.
  function autoscroll(y) {
    var h = window.innerHeight, step = y < EDGE ? -12 : y > h - EDGE ? 12 : 0;
    if (!step) { clearInterval(scrollTimer); scrollTimer = null; return; }
    if (scrollTimer) return;
    scrollTimer = setInterval(function () {
      if (!drag) { clearInterval(scrollTimer); scrollTimer = null; return; }
      window.scrollBy(0, step);
      move(drag.x, drag.y);
    }, 16);
  }

  function end(commit) {
    if (!drag) return;
    clearInterval(scrollTimer); scrollTimer = null;
    var d = drag, p = d.place;
    drag = null;
    justEnded = true;
    setTimeout(function () { justEnded = false; }, 0);
    d.ghost.remove();
    d.line.remove();
    d.card.classList.remove("is-drag-source");
    document.documentElement.classList.remove("yn-dragging");
    document.querySelectorAll(".yn-drop-target").forEach(function (z) { z.classList.remove("yn-drop-target"); });
    if (!commit || !p || !window.htmx) return;
    var values;
    if (p.unscheduled) {
      // §16.3: a firm item goes through proposed — ask, then both steps at once.
      if (d.firm && !window.confirm("Unlock and unschedule? It stops counting towards planning.")) return;
      values = { day: "unscheduled" };
    } else {
      values = { day: p.day };
      if (p.over) values[p.before ? "before_id" : "after_id"] = p.over.getAttribute("data-id");
    }
    // Another server's trip (SPEC-14 §9): which version of the item was dragged.
    if (d.card.hasAttribute("data-version")) values.version = d.card.getAttribute("data-version");
    var trip = body().getAttribute("data-trip");
    htmx.ajax("POST", "/trips/" + trip + "/activity/" + d.card.getAttribute("data-id") + "/move",
              { target: "#timeline-body", swap: "outerHTML", values: values });
  }

  function cancelPending() {
    if (pending) { clearTimeout(pending.timer); pending = null; }
  }

  // ---------------------------------------------------------------- pointer wiring
  document.addEventListener("pointerdown", function (e) {
    if (drag || e.button > 0) return;
    var card = movableFrom(e.target);
    if (!card) return;
    var onHandle = !!e.target.closest(".yn-drag-handle");
    if (e.pointerType === "mouse") {
      if (!onHandle) return;                              // a mouse drags from the handle
      e.preventDefault();                                 // no text selection
      pending = { card: card, x: e.clientX, y: e.clientY, touch: false, timer: null };
      return;
    }
    // Touch or pen: a long press on the row, so a swipe still scrolls.
    if (!e.target.closest("summary") || e.target.closest("button, a, input, select")) return;
    pending = { card: card, x: e.clientX, y: e.clientY, touch: true, timer: setTimeout(function () {
      if (pending) start(pending.card, pending.x, pending.y);
    }, LONG_PRESS) };
  });

  document.addEventListener("pointermove", function (e) {
    if (drag) { e.preventDefault(); move(e.clientX, e.clientY); return; }
    if (!pending) return;
    var far = Math.abs(e.clientX - pending.x) > SLOP || Math.abs(e.clientY - pending.y) > SLOP;
    if (!far) return;
    if (pending.touch) { cancelPending(); return; }       // a swipe: let it scroll
    start(pending.card, e.clientX, e.clientY);            // a mouse drag from the handle
    pending = null;
  });

  // While dragging on touch, the finger moves the item, not the page.
  document.addEventListener("touchmove", function (e) {
    if (drag) e.preventDefault();
  }, { passive: false });

  document.addEventListener("pointerup", function () {
    if (drag) { pending = null; end(true); return; }
    cancelPending();
  });
  document.addEventListener("pointercancel", function () { cancelPending(); end(false); });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") end(false); });
  // A long press shouldn't open the phone's context menu, and the click that
  // ends a drag shouldn't toggle the card it was dropped on.
  document.addEventListener("contextmenu", function (e) {
    if (drag || pending) e.preventDefault();
  });
  document.addEventListener("click", function (e) {
    if (justEnded) { e.preventDefault(); e.stopPropagation(); }
  }, true);
})();
