/* An invitation to a trip on another server comes after the "#" of /trips/join
   (SPEC-14 §3). Signing in on the way would lose it, so it waits in this tab until
   join_trip.js takes it out again, whoever signs them in. Nothing else after a "#" is kept. */
(function () {
  "use strict";
  var next = document.querySelector("input[name=next]");
  if (!next || next.value !== "/trips/join" || !/^#https?(:|%3a)/i.test(location.hash)) return;
  try {
    sessionStorage.setItem("join-invitation", location.hash.slice(1));
    history.replaceState(null, "", location.pathname + location.search);
  } catch (e) { /* no storage here: they open the invitation again */ }
})();
