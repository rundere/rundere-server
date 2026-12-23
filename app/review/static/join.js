/* The page behind an invitation to a linked trip (SPEC-14 §3, /join).

   The code is in this page's address after the "#", which a browser never sends.
   It is posted once, to ask what the invitation is for, and handed to the person's
   own server the same way, after a "#". Everything shown is set as text. */
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var code = location.hash.slice(1);

  function say(text) { $("join-status").textContent = text; $("join-status").hidden = !text; }

  // "rundere.example.com", or the address of any page on it. https only: the page
  // it leads to is given the code.
  function server(typed) {
    var text = typed.trim();
    if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(text)) text = "https://" + text;
    try {
      var url = new URL(text);
      return url.protocol === "https:" && url.hostname && !url.username && !url.password ? url.origin : null;
    } catch (e) { return null; }
  }

  function day(iso) {
    return new Date(iso + "T12:00:00").toLocaleDateString(undefined,
      { day: "numeric", month: "short", year: "numeric" });
  }

  function show(found) {
    var trip = found.trip;
    $("join-by").textContent = found.invited_by || "Someone";
    $("join-trip").textContent = trip.name;
    var dates = [trip.start_date, trip.end_date].filter(Boolean).map(day).join(" – ");
    $("join-dates").textContent = dates ? " (" + dates + ")" : "";
    $("join-what").textContent = "Your server will keep a copy of its dates, who is on it and the timeline" +
      (found.details ? ", with notes and booking references." : ".");
    say("");
    $("join-found").hidden = false;
  }

  $("join-form").addEventListener("submit", function (e) {
    e.preventDefault();
    var origin = server($("join-server").value);
    $("join-bad").hidden = !!origin;
    if (origin) location.href = origin + "/trips/join#" + encodeURIComponent(location.href);
  });

  if (!code) return say("This address is missing its invitation. Open the link you were sent, whole.");
  fetch("/link/v1/preview", { method: "POST", headers: { "Content-Type": "application/json" },
                              body: JSON.stringify({ code: code }) })
    .then(function (r) {
      if (r.ok) return r.json().then(show);
      say(r.status === 404
        ? "This invitation can't be used. It may have run out, been used already or been cancelled. Ask for a new one."
        : "The invitation couldn't be looked up. Try again in a few minutes.");
    })
    .catch(function () { say("The invitation couldn't be looked up. Check your connection and try again."); });
})();
