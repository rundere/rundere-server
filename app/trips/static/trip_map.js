// The trip page's Map tab (SPEC-8 §17, D-256, YONDER-413). Leaflet is vendored
// (no CDN) and tiles come through the server (/places/map/tiles, D-218); with no
// tile template the lines and pins sit on a plain background (D-146).
//
// The data (/trips/{id}/map.json, app/trips/trip_map.py) is fetched the first time
// the tab is shown: Leaflet can't measure a map built inside a hidden panel. Every
// server string reaches the page as text, never as HTML.
(function () {
  'use strict';

  var el = document.getElementById('trip-map');
  if (!el) return;
  var panel = el.closest('.yn-tabpanel');
  var map = null, data = null, loading = false;
  var layers = {};                       // kind (or kind + '~p') -> L.layerGroup
  var PROP = 'proposals';                // the editors' proposals layer (D-252)

  // A pure proposal (no firm date yet) is drawn in its kind's proposals
  // layer, dashed; the "Proposals" toggle hides them all (SPEC-8 §16.2). Only
  // the trip's editors ever get one: a viewer's data has none.
  function isProp(f) { return f.plan_status === 'proposed'; }
  function shown(kind, prop, off) {
    return off.indexOf(kind) === -1 && (!prop || off.indexOf(PROP) === -1);
  }
  var STORE = 'rundere.tripMapHidden';   // sign-in off: the browser remembers (D-256)

  function status(text) {
    var s = document.getElementById('tm-status');
    if (s) s.textContent = text;
  }

  function boxes() {
    return Array.prototype.slice.call(document.querySelectorAll('[data-map-kind]'));
  }

  function hidden() {
    return boxes().filter(function (b) { return !b.checked; })
      .map(function (b) { return b.dataset.mapKind; });
  }

  // Sign-in off: nothing comes from the account, so restore the browser's choice.
  if (!el.dataset.save) {
    try {
      var kept = JSON.parse(localStorage.getItem(STORE) || '[]');
      boxes().forEach(function (b) { b.checked = kept.indexOf(b.dataset.mapKind) === -1; });
    } catch (e) { /* private mode: everything shown */ }
  }

  function save() {
    var off = hidden();
    if (!el.dataset.save) {
      try { localStorage.setItem(STORE, JSON.stringify(off)); } catch (e) { /* ignore */ }
      return;
    }
    var body = new FormData();
    off.forEach(function (k) { body.append('hidden', k); });
    fetch(el.dataset.save, {
      method: 'POST', credentials: 'same-origin', keepalive: true,
      headers: { 'X-Requested-With': 'fetch' }, body: body
    }).catch(function () { status('Your map choice could not be saved.'); });
  }

  function when(f) {
    if (isProp(f)) {
      return f.proposed_starts_at ? 'Proposed ' + day(f.proposed_starts_at) : 'Proposed, no date yet';
    }
    return f.starts_at ? day(f.starts_at) : 'No date yet';
  }
  function day(iso) {
    var d = iso.slice(0, 10), t = iso.slice(11, 16);
    var day = new Date(d + 'T00:00:00Z');
    var txt = isNaN(day) ? d : day.toLocaleDateString(undefined,
      { weekday: 'short', day: 'numeric', month: 'short', timeZone: 'UTC' });
    return t ? txt + ', ' + t : txt;
  }

  // Open the item on the Timeline: switch tabs through the tab button (so the
  // page's own tab code runs), then open and show its card.
  function toTimeline(id) {
    var tab = document.querySelector('.yn-tab[data-tab="timeline"]');
    if (tab) tab.click();
    var card = document.getElementById('act-' + id);
    if (!card) return;
    // Open everything around it too: its day group (Unscheduled starts closed)
    // and a collapsed Timeline section.
    for (var p = card; p; p = p.parentElement) {
      if (p.tagName === 'DETAILS') p.open = true;
      if (p.classList && p.classList.contains('yn-sec')) p.classList.remove('collapsed');
    }
    card.scrollIntoView({ block: 'center', behavior: 'smooth' });
  }

  function itemLink(f) {
    var a = document.createElement('a');
    a.href = '#timeline';
    a.className = 'tm-to-timeline';
    a.textContent = 'Show on timeline';
    a.addEventListener('click', function (e) { e.preventDefault(); toTimeline(f.id); });
    return a;
  }

  function popup(f) {
    var box = document.createElement('div');
    box.className = 'tm-pop';
    var h = document.createElement('strong');
    h.textContent = f.title;
    var meta = document.createElement('div');
    meta.className = 'tm-pop-meta';
    meta.textContent = f.type_label + ' · ' + when(f);
    box.appendChild(h);
    box.appendChild(meta);
    if (!isProp(f) && f.proposed_starts_at) {
      // A firm item with a change proposed: firm until it's locked in (§16.1).
      var change = document.createElement('div');
      change.className = 'tm-pop-meta tm-pop-proposed';
      change.textContent = 'Proposed: ' + day(f.proposed_starts_at);
      box.appendChild(change);
    }
    if (f.subtitle) {
      var sub = document.createElement('div');
      sub.className = 'tm-pop-sub';
      sub.textContent = f.subtitle;
      box.appendChild(sub);
    }
    box.appendChild(itemLink(f));
    return box;
  }

  // A line's longitudes run on past ±180 (an arc over the date line); put each pin
  // on the same copy of the world as the line it belongs to.
  function nearLon(lon, ref) {
    while (lon - ref > 180) lon -= 360;
    while (lon - ref < -180) lon += 360;
    return lon;
  }

  function draw() {
    Object.keys(layers).forEach(function (k) { map.removeLayer(layers[k]); });
    layers = {};
    (data.kinds || []).forEach(function (k) { layers[k.key] = L.layerGroup(); });
    (data.features || []).forEach(function (f) {
      var prop = isProp(f), key = prop ? f.kind + '~p' : f.kind;
      var group = layers[key] || (layers[key] = L.layerGroup());
      var line = f.line && f.line.points && f.line.points.length > 1 ? f.line.points : null;
      if (line) {
        L.polyline(line, { color: f.colour, weight: 3, opacity: prop ? 0.6 : 0.85,
                           dashArray: (prop || f.line.dashed) ? '6 7' : null })
          .bindPopup(function () { return popup(f); }).addTo(group);
      }
      (f.pins || []).forEach(function (p, i) {
        var lon = p.lon;
        if (line) lon = nearLon(lon, (i === 0 ? line[0] : line[line.length - 1])[1]);
        var m = L.circleMarker([p.lat, lon], prop
          ? { radius: 7, color: f.colour, weight: 2, dashArray: '3 3', fillColor: f.colour, fillOpacity: 0.3 }
          : { radius: 7, color: '#fff', weight: 2, fillColor: f.colour, fillOpacity: 1 }).bindPopup(function () { return popup(f); });
        // A text node: a label is text, whatever it holds.
        if (p.label) m.bindTooltip(document.createTextNode(p.label), { direction: 'top', offset: [0, -6] });
        m.addTo(group);
      });
    });
    apply(true);
  }

  // Show the kinds that are ticked, refresh the side panel, and (the first time)
  // fit the map to what is shown.
  function apply(fit) {
    var off = hidden();
    var bounds = null;
    Object.keys(layers).forEach(function (k) {
      var on = shown(k.split('~')[0], k.slice(-2) === '~p', off);
      if (on) {
        layers[k].addTo(map);
        layers[k].eachLayer(function (l) {
          var b = l.getBounds ? l.getBounds() : L.latLngBounds([l.getLatLng()]);
          bounds = bounds ? bounds.extend(b) : L.latLngBounds(b.getSouthWest(), b.getNorthEast());
        });
      } else {
        map.removeLayer(layers[k]);
      }
    });
    side(off);
    if (fit) {
      if (bounds && bounds.isValid()) map.fitBounds(bounds, { padding: [32, 32], maxZoom: 14 });
      else map.setView([20, 0], 2);
    }
    var visible = (data.features || []).filter(function (f) { return shown(f.kind, isProp(f), off); });
    status(data.features && data.features.length
      ? (visible.length ? '' : 'Everything on this trip is hidden by the filters above.')
      : 'Nothing on this trip has a place on the map yet.');
  }

  function side(off) {
    var list = document.getElementById('tm-side-list');
    var empty = document.getElementById('tm-side-empty');
    if (!list) return;
    list.textContent = '';
    var rows = (data.unplaced || []).filter(function (u) { return shown(u.kind, isProp(u), off); });
    rows.forEach(function (u) {
      var li = document.createElement('li');
      li.className = 'tm-side-item';
      var t = document.createElement('div');
      t.className = 'tm-side-title';
      t.textContent = u.title;
      var why = [];
      if (u.no_date) why.push(isProp(u) ? 'Unscheduled' : 'No date yet');
      if (u.no_pin) why.push('No place found');
      var meta = document.createElement('div');
      meta.className = 'tm-side-meta';
      meta.textContent = u.type_label + ' · ' + why.join(' · ');
      li.appendChild(t);
      li.appendChild(meta);
      li.appendChild(itemLink(u));
      list.appendChild(li);
    });
    if (empty) empty.hidden = rows.length > 0;
  }

  function build() {
    if (map || loading) { if (map) map.invalidateSize(); return; }
    if (!window.L) { status('The map could not load.'); return; }
    loading = true;
    status('Loading the map…');
    fetch(el.dataset.url, { credentials: 'same-origin', headers: { 'Accept': 'application/json' } })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (json) {
        data = json;
        var canvas = document.createElement('div');
        canvas.className = 'tm-canvas';
        el.appendChild(canvas);
        map = L.map(canvas, { minZoom: 1, maxZoom: 18, worldCopyJump: false });
        if (el.dataset.tiles) {
          L.tileLayer(el.dataset.tiles, {
            maxZoom: 18,
            attribution: (el.dataset.attribution || '').replace(/[&<>"']/g, function (c) {
              return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
            })
          }).addTo(map);
        } else {
          el.classList.add('tm-plain');      // no tile server: a plain background (D-146)
        }
        draw();
        requestAnimationFrame(function () { if (map) map.invalidateSize(); });
      })
      .catch(function () { status('The map could not load.'); })
      .then(function () { loading = false; });
  }

  boxes().forEach(function (b) {
    b.addEventListener('change', function () {
      save();
      if (map && data) apply(false);
    });
  });

  // A move or lock on the timeline (D-253) can change what's firm: once the map
  // is built, fetch its data again and redraw. Before that, the first build
  // fetches it fresh anyway.
  document.addEventListener('rundere:timeline', function () {
    if (!map || loading) return;
    fetch(el.dataset.url, { credentials: 'same-origin', headers: { 'Accept': 'application/json' } })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (json) { data = json; if (map) draw(); })
      .catch(function () {});
  });

  // Build when the tab is shown: now (a #map link) or on its first click. The
  // page's tab code only flips classes, so watch for that.
  function maybe() { if (panel && panel.classList.contains('active')) build(); }
  if (panel && window.MutationObserver) {
    new MutationObserver(maybe).observe(panel, { attributes: true, attributeFilter: ['class'] });
  }
  maybe();
})();
