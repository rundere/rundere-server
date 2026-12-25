/* Trips > Join a trip (SPEC-14 §3).

   The host's /join page leads here with the invitation after the "#", which no
   browser sends. It goes into the form and out of the address, and then waits: only
   the person's own click asks the other server anything. */
(function () {
  "use strict";
  var KEPT = "join-invitation";          // left by login_keep.js when they had to sign in
  var field = document.getElementById("invitation");

  // A second click while the first is on its way would only wait for it.
  document.querySelectorAll("form[data-once]").forEach(function (form) {
    form.addEventListener("submit", function () {
      var button = form.querySelector("button[type=submit]");
      button.setAttribute("aria-busy", "true");
      setTimeout(function () { button.disabled = true; }, 0);
    });
  });
  // Back from the next page: the browser may show this one as it was left.
  window.addEventListener("pageshow", function () {
    document.querySelectorAll("form[data-once] button").forEach(function (b) {
      b.disabled = false; b.removeAttribute("aria-busy");
    });
  });
  if (!field) return;

  function read() {
    var hash = location.hash.slice(1);
    try {
      hash = hash || sessionStorage.getItem(KEPT) || "";
      sessionStorage.removeItem(KEPT);
    } catch (e) { /* no storage here: they paste it */ }
    if (!hash) return;
    try { field.value = decodeURIComponent(hash); } catch (e) { return; }
    history.replaceState(null, "", location.pathname);
    show();
  }

  function show() {
    var says = document.getElementById("invitation-host"), host = "";
    try { host = new URL(field.value.trim()).host; } catch (e) { /* not an address yet */ }
    says.textContent = host ? "This trip is on " + host + "." : "";
    says.hidden = !host;
  }

  field.addEventListener("input", show);
  window.addEventListener("hashchange", read);
  read();
})();
