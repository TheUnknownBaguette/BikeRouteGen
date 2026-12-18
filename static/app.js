// Plan-form behaviour. Kept in a static file (not inline) so the page can use a
// strict Content-Security-Policy with script-src 'self' (no 'unsafe-inline').

// While a plan runs: disable the button and show a progress overlay on the map
// that walks through what the planner is doing.
(function () {
  var form = document.getElementById('planform');
  if (!form) return;
  var STEPS = ['Checking the wind forecast…', 'Sketching loops around your start…',
               'Routing candidates on real roads…', 'Reading surfaces & traffic…',
               'Scoring each route on the wind you’ll meet…', 'Picking the best options…'];
  form.addEventListener('submit', function () {
    // the map's area, so a typed address without a town resolves locally
    var c = window.wrMapCenter && window.wrMapCenter();
    if (c) {
      document.getElementById('near_lat').value = c.lat.toFixed(4);
      document.getElementById('near_lng').value = c.lng.toFixed(4);
    }
    var go = document.getElementById('go');
    var overlay = document.getElementById('loading');
    var step = document.getElementById('loading-step');
    if (go) { go.disabled = true; go.lastChild.textContent = ' Planning…'; }
    if (overlay) overlay.hidden = false;
    var i = 0;
    // each step cross-fades into the next rather than snapping
    if (step) setInterval(function () {
      if (i === STEPS.length - 1) return;
      i++;
      step.classList.add('swap');
      setTimeout(function () { step.textContent = STEPS[i]; step.classList.remove('swap'); }, 200);
    }, 5500);
  });
  // coming back via the browser's back button: un-stick the busy state
  window.addEventListener('pageshow', function (e) {
    if (!e.persisted) return;
    var go = document.getElementById('go');
    var overlay = document.getElementById('loading');
    if (go) { go.disabled = false; go.lastChild.textContent = ' Plan my rides'; }
    if (overlay) overlay.hidden = true;
  });
})();

// Tell the map a start point was chosen in the panel (suggestion / my location).
function wrPicked(lat, lng, label, zoom) {
  var f = function (id, v) { var el = document.getElementById(id); if (el) el.value = v; };
  f('picked_lat', lat); f('picked_lng', lng); f('picked_label', label); f('location', label);
  try { window.dispatchEvent(new CustomEvent('wr:picked', { detail: { lat: +lat, lng: +lng, zoom: zoom || 0 } })); } catch (e) {}
}

// "Use my location" button.
(function () {
  var btn = document.getElementById('locate');
  if (!btn) return;
  if (!('geolocation' in navigator)) { btn.hidden = true; return; }
  btn.addEventListener('click', function () {
    btn.disabled = true;
    navigator.geolocation.getCurrentPosition(function (pos) {
      btn.disabled = false;
      var lat = pos.coords.latitude.toFixed(5), lng = pos.coords.longitude.toFixed(5);
      wrPicked(lat, lng, lat + ', ' + lng);
    }, function () { btn.disabled = false; }, { enableHighAccuracy: true, timeout: 10000 });
  });
})();

// Pace unit follows the distance unit (mph / km/h).
(function () {
  var lbl = document.getElementById('speed-unit');
  if (!lbl) return;
  document.querySelectorAll('input[name="unit"]').forEach(function (r) {
    r.addEventListener('change', function () { if (r.checked) lbl.textContent = r.value === 'km' ? 'km/h' : 'mph'; });
  });
})();

// Start-time field. Defaults to the next quarter hour a few minutes out (3:48 ->
// 4:00, never a time already gone), with quick picks for the usual ride times and
// a line under it that reads the choice back: when that is, when you'd be home at
// your pace, and whether that's after dark where you start.
(function () {
  var start = document.getElementById('start');
  if (!start) return;
  var hint = document.getElementById('when-hint');
  var chips = document.querySelectorAll('.chip[data-when]');
  var touched = false;                                 // the rider set it themselves

  function pad(n) { return (n < 10 ? '0' : '') + n; }
  function value(d) {                                  // 'YYYY-MM-DDTHH:MM', local
    return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) +
           'T' + pad(d.getHours()) + ':' + pad(d.getMinutes());
  }
  function parse(v) {
    var m = /^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d)/.exec(v || '');
    return m ? new Date(+m[1], m[2] - 1, +m[3], +m[4], +m[5]) : null;
  }
  function quarter(d, minAhead) {                      // next :00/:15/:30/:45 past d + minAhead
    var t = new Date(d.getTime() + minAhead * 60000);
    var q = Math.ceil((t.getHours() * 60 + t.getMinutes() + (t.getSeconds() ? 1 : 0)) / 15) * 15;
    return new Date(t.getFullYear(), t.getMonth(), t.getDate(), 0, q);
  }
  function at(daysAhead, h) {
    var n = new Date();
    return new Date(n.getFullYear(), n.getMonth(), n.getDate() + daysAhead, h, 0);
  }
  var DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
  // the next weekend morning ride: Saturday 8 AM, or Sunday once Saturday's has gone
  function weekend() {
    var n = new Date(), d = n.getDay();
    var ahead = d === 6 ? (n.getHours() < 8 ? 0 : 1) : d === 0 ? (n.getHours() < 8 ? 0 : 6) : 6 - d;
    return at(ahead, 8);
  }
  function morning() { return new Date().getHours() < 5 ? at(0, 7) : at(1, 7); }
  var PRESETS = {
    now: function () { return quarter(new Date(), 5); },
    hour: function () { return quarter(new Date(), 60); },
    morning: morning,
    weekend: weekend
  };
  function labelChips() {
    chips.forEach(function (c) {
      var k = c.getAttribute('data-when');
      if (k === 'morning') c.lastChild.textContent = (new Date().getHours() < 5 ? 'This morning' : 'Tomorrow') + ' 7 AM';
      if (k === 'weekend') c.lastChild.textContent = DAYS[weekend().getDay()] + ' 8 AM';
    });
  }

  // --- sunrise / sunset (the usual NOAA approximation; good to a minute or two)
  function sun(day, lat, lng) {
    var rad = Math.PI / 180, dayMs = 864e5, J1970 = 2440588, J2000 = 2451545, e = rad * 23.4397;
    var lw = rad * -lng, phi = rad * lat;
    var noon = new Date(day.getFullYear(), day.getMonth(), day.getDate(), 12).getTime();
    var n = Math.round(noon / dayMs - 0.5 + J1970 - J2000 - 0.0009 - lw / (2 * Math.PI));
    var ds = 0.0009 + lw / (2 * Math.PI) + n;
    var M = rad * (357.5291 + 0.98560028 * ds);
    var C = rad * (1.9148 * Math.sin(M) + 0.02 * Math.sin(2 * M) + 0.0003 * Math.sin(3 * M));
    var L = M + C + rad * 102.9372 + Math.PI;
    var dec = Math.asin(Math.sin(L) * Math.sin(e));
    var Jnoon = J2000 + ds + 0.0053 * Math.sin(M) - 0.0069 * Math.sin(2 * L);
    var cosw = (Math.sin(rad * -0.833) - Math.sin(phi) * Math.sin(dec)) / (Math.cos(phi) * Math.cos(dec));
    if (cosw < -1 || cosw > 1) return null;              // polar day or night
    var Jset = J2000 + 0.0009 + (Math.acos(cosw) + lw) / (2 * Math.PI) + n +
               0.0053 * Math.sin(M) - 0.0069 * Math.sin(2 * L);
    function date(j) { return new Date((j + 0.5 - J1970) * dayMs); }
    return { rise: date(2 * Jnoon - Jset), set: date(Jset) };
  }
  // where the ride starts, as far as the page knows: the picked start, the map
  // once zoomed in to a region, else your last start
  function place() {
    var la = parseFloat((document.getElementById('picked_lat') || {}).value);
    var ln = parseFloat((document.getElementById('picked_lng') || {}).value);
    if (isFinite(la) && isFinite(ln)) return { lat: la, lng: ln };
    var c = window.wrMapCenter && window.wrMapCenter(), z = window.wrMapZoom && window.wrMapZoom();
    if (c && z >= 7) return c;
    try {
      var last = JSON.parse(localStorage.getItem('windroute:last-start') || 'null');
      if (last && isFinite(last.lat)) return { lat: +last.lat, lng: +last.lng };
    } catch (e) {}
    return null;
  }
  function clock(d) {
    var h = d.getHours(), m = d.getMinutes();
    return ((h + 11) % 12 + 1) + ':' + pad(m) + ' ' + (h < 12 ? 'AM' : 'PM');
  }
  function dayWord(d) {
    var n = new Date(), a = new Date(n.getFullYear(), n.getMonth(), n.getDate());
    var diff = Math.round((new Date(d.getFullYear(), d.getMonth(), d.getDate()) - a) / 864e5);
    if (diff === 0) return 'Today';
    if (diff === 1) return 'Tomorrow';
    if (diff > 1 && diff < 7) return ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'][d.getDay()];
    return d.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' });
  }
  function rideHours() {
    var dist = parseFloat((document.getElementById('distance') || {}).value);
    var pace = parseFloat((document.getElementById('speed') || {}).value);
    return dist > 0 && pace > 0 ? dist / pace : null;   // same unit for both
  }

  function update() {
    var d = parse(start.value), now = new Date();
    var cur = start.value;
    chips.forEach(function (c) {
      var on = value(PRESETS[c.getAttribute('data-when')]()) === cur;
      c.classList.toggle('on', on);
      c.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    if (!hint) return;
    if (!d) { hint.textContent = ''; return; }
    if (d < new Date(now.getTime() - 5 * 60000)) {
      hint.textContent = 'That time has already passed. Pick Now or a new time.';
      hint.classList.add('hint-warn');
      return;
    }
    hint.classList.remove('hint-warn');
    var mins = Math.round((d - now) / 60000);
    var when = mins < 60 && dayWord(d) === 'Today'
      ? (mins <= 1 ? 'Right now' : 'In ' + mins + ' min') + ' (' + clock(d) + ')'
      : dayWord(d) + ' at ' + clock(d);
    var hrs = rideHours(), end = hrs ? new Date(d.getTime() + hrs * 3600000) : null;
    var back = end ? 'back around ' + clock(end) : '';
    var p = place(), s = p && sun(d, p.lat, p.lng), dark = false, sunNote = '';
    if (s) {
      if (d < s.rise) { sunNote = 'before sunrise (' + clock(s.rise) + ')'; dark = true; }
      else if (d >= s.set) { sunNote = 'after dark (sunset ' + clock(s.set) + ')'; dark = true; }
      else if (end && end > s.set) { back += ', after sunset (' + clock(s.set) + ')'; dark = true; }
      else if (!end || s.set - end < 2 * 3600000) sunNote = 'sunset ' + clock(s.set);   // only when it's close
    }
    var parts = [when + (sunNote && dark ? ', ' + sunNote : '')];
    if (back) parts.push(back);
    if (sunNote && !dark) parts.push(sunNote);
    hint.textContent = parts.join(' · ') + (dark ? '. Bring lights.' : '');
    hint.classList.toggle('hint-warn', dark);
  }

  // a fresh form, or one left open / brought back with a time that's gone: the
  // next quarter hour
  var given = parse(start.value);
  if (!given || given < new Date(Date.now() - 5 * 60000)) start.value = value(PRESETS.now());
  else touched = true;                                 // "Edit plan" brought back a time you chose
  labelChips();
  chips.forEach(function (c) {
    c.addEventListener('click', function () {
      start.value = value(PRESETS[c.getAttribute('data-when')]());
      touched = c.getAttribute('data-when') !== 'now';
      update();
    });
  });
  start.addEventListener('input', function () { touched = true; update(); });
  ['distance', 'speed'].forEach(function (id) {
    var el = document.getElementById(id);
    if (el) el.addEventListener('input', update);
  });
  window.addEventListener('wr:picked', update);
  window.addEventListener('wr:moved', update);
  // keep "in 12 min" true, and an untouched default from slipping into the past
  setInterval(function () {
    if (!touched) {
      var d = parse(start.value);
      if (!d || d < new Date()) start.value = value(PRESETS.now());
    }
    labelChips();
    update();
  }, 30000);
  // planning an untouched default: the soonest time, not one picked minutes ago
  var form = start.form;
  if (form) form.addEventListener('submit', function () {
    var d = parse(start.value);
    if (!touched || (d && d < new Date())) start.value = value(PRESETS.now());
  });
  update();
})();

// Advanced options: staging quick picks, the surface choice explained, the leeway
// unit following the distance unit, and a summary on the closed header of what's
// changed from the defaults.
(function () {
  var more = document.getElementById('more');
  if (!more) return;
  var area = document.getElementById('ride_area');
  document.querySelectorAll('.chip[data-area]').forEach(function (c) {
    c.addEventListener('click', function () { if (area) { area.value = c.getAttribute('data-area'); sync(); } });
  });
  var sh = document.getElementById('surface-hint'), tolU = document.getElementById('tol-unit');
  var aside = document.getElementById('more-aside'), plain = aside ? aside.textContent : '';
  var NAMES = { '6': 'quick search', '16': 'thorough search', osm: 'detailed surface', both: 'both surface sources' };
  function checked(name) { var el = more.querySelector('input[name="' + name + '"]:checked'); return el ? el.value : ''; }
  function sync() {
    var src = checked('surface_source') || 'ors';
    if (sh) sh.textContent = sh.getAttribute('data-' + src) || '';
    var unit = document.querySelector('input[name="unit"]:checked');
    if (tolU && unit) tolU.textContent = unit.value === 'km' ? 'km' : 'mi';
    var a = area ? area.value.trim() : '';
    document.querySelectorAll('.chip[data-area]').forEach(function (c) {
      c.classList.toggle('on', c.getAttribute('data-area').toLowerCase() === a.toLowerCase());
    });
    var shapes = [].map.call(more.querySelectorAll('input[name="shapes"]:checked'), function (i) { return i.value; });
    var bits = [];
    if (shapes.join() !== 'loop,lollipop,rectangle') bits.push(shapes.length ? shapes.join(', ') : 'no shapes');
    if (NAMES[checked('candidates')]) bits.push(NAMES[checked('candidates')]);
    if (NAMES[src]) bits.push(NAMES[src]);
    if (a) bits.push('staging: ' + a);
    if (more.querySelector('input[name="refine"]:checked')) bits.push('polish');
    if (more.querySelector('input[name="classify"]:checked')) bits.push('terrain');
    if (aside) { aside.textContent = bits.length ? bits.join(' · ') : plain; aside.classList.toggle('changed', !!bits.length); }
  }
  more.addEventListener('change', sync);
  if (area) area.addEventListener('input', sync);
  document.querySelectorAll('input[name="unit"]').forEach(function (r) { r.addEventListener('change', sync); });
  sync();
})();

// Distance quick-pick chips: clicking one fills the distance field.
(function () {
  var dist = document.getElementById('distance');
  if (!dist) return;
  document.querySelectorAll('.chip[data-dist]').forEach(function (chip) {
    chip.addEventListener('click', function () {
      dist.value = chip.getAttribute('data-dist');
      dist.focus();
    });
  });
})();

// Location field: type-ahead suggestions from the same-origin /suggest proxy.
// Built to feel instant even though the geocoder can take 1-3 s per lookup:
//  - results already fetched are cached here, so as you keep typing the list
//    narrows immediately from the closest earlier lookup while a fresh one runs;
//  - lookups are biased toward the area the map is showing (local places first);
//  - superseded lookups are cancelled, a spinner shows while one is in flight;
//  - focusing the field when it's empty offers your recent starts, no lookup at all.
(function () {
  var input = document.getElementById('location');
  if (!input) return;
  var holder = input.closest('.ac') || input.parentNode;
  var list = document.createElement('ul');
  list.className = 'ac-list';
  list.hidden = true;
  list.setAttribute('role', 'listbox');
  holder.appendChild(list);
  var spin = document.createElement('span');
  spin.className = 'ac-spin';
  spin.hidden = true;
  holder.appendChild(spin);

  var pLat = document.getElementById('picked_lat');
  var pLng = document.getElementById('picked_lng');
  var pLabel = document.getElementById('picked_label');
  function clearPicked() {            // typing invalidates any previously picked point
    if (pLat) pLat.value = '';
    if (pLng) pLng.value = '';
    if (pLabel) pLabel.value = '';
  }

  var RECENT_KEY = 'windroute:recent-starts', RECENT_MAX = 5, DEBOUNCE_MS = 60;
  var cache = {};                     // 'query|lat,lng' -> items
  var items = [], sel = -1, timer = null, lastQ = '', ctrl = null, showingRecent = false;

  function loadRecent() {
    try { var r = JSON.parse(localStorage.getItem(RECENT_KEY) || '[]'); return Array.isArray(r) ? r : []; }
    catch (e) { return []; }
  }
  function saveRecent(it) {
    if (!it || !it.label || !isFinite(it.lat) || !isFinite(it.lng) ||
        /^\s*[-+]?\d{1,3}(\.\d+)?\s*,\s*[-+]?\d{1,3}(\.\d+)?\s*$/.test(it.label)) return;    // skip raw lat,lng pins
    // (not house-number addresses: "5205 Kingston Ave" starts with a digit too)
    // one entry per place: the same spot saved under an older label is replaced
    var r = loadRecent().filter(function (x) {
      return x.label !== it.label && !(Math.abs(x.lat - it.lat) < 0.0005 && Math.abs(x.lng - it.lng) < 0.0006);
    });
    r.unshift({ label: it.label, lat: +it.lat, lng: +it.lng });
    try { localStorage.setItem(RECENT_KEY, JSON.stringify(r.slice(0, RECENT_MAX))); } catch (e) {}
  }

  function norm(s) { return s.toLowerCase().normalize('NFD').replace(/[̀-ͯ]/g, ''); }
  function tokens(q) { return norm(q).split(/[\s,]+/).filter(Boolean); }
  // A label's words with St/Ave/Ln... spelled out, so "kingston avenue" finds a saved
  // "Kingston Ave" and "kingston ave" a saved "Kingston Avenue".
  function words(s) {
    return norm(s).split(/[^a-z0-9]+/).filter(Boolean).map(function (w) { return ABBR[w] || w; });
  }
  // where token t starts a word in normalized label l (-1 if nowhere), so "p"
  // matches "Park" but not "carPenter"
  function wordAt(l, t) {
    for (var at = l.indexOf(t); at !== -1; at = l.indexOf(t, at + 1)) {
      if (at === 0 || !/[a-z0-9]/.test(l.charAt(at - 1))) return at;
    }
    return -1;
  }
  // every typed word starts a word of the label (abbreviations either way)
  function matches(label, toks) {
    var lw = words(label);
    return toks.every(function (t) {
      var full = ABBR[t];
      return lw.some(function (w) { return w.indexOf(t) === 0 || (full && w.indexOf(full) === 0); });
    });
  }
  // Where the rider is looking: the map once zoomed in to region level; on a fresh
  // page (map on the whole country) the last start they picked, else the map.
  function area() {
    var c = window.wrMapCenter && window.wrMapCenter();
    var z = window.wrMapZoom && window.wrMapZoom();
    if (c && z >= 8) return { lat: c.lat, lng: c.lng, local: true };
    var r = loadRecent()[0];
    if (r && isFinite(r.lat) && isFinite(r.lng)) return { lat: +r.lat, lng: +r.lng, local: true };
    return c ? { lat: c.lat, lng: c.lng, local: false } : null;
  }
  // your recent starts that match what's typed so far: shown at once, on top
  function recentMatches(q) {
    var toks = tokens(q);
    if (!toks.length) return [];
    return loadRecent().filter(function (r) { return r && r.label && matches(r.label, toks); })
      .map(function (r) { return { label: r.label, lat: +r.lat, lng: +r.lng, recent: true }; });
  }
  function bias() {
    var a = area();
    return a ? a.lat.toFixed(1) + ',' + a.lng.toFixed(1) : '';
  }
  // The best cached answer for q: the longest earlier query that q starts with,
  // narrowed to labels that still contain every word typed.
  function fromCache(q) {
    var nq = norm(q), b = bias(), best = null;
    Object.keys(cache).forEach(function (k) {
      var cut = k.lastIndexOf('|'), kq = k.slice(0, cut);
      if (k.slice(cut + 1) === b && nq.indexOf(kq) === 0 && (best === null || kq.length > best.length)) best = kq;
    });
    if (best === null) return null;
    var toks = tokens(q);
    return cache[best + '|' + b].filter(function (it) { return matches(it.label, toks); });
  }

  function close() { list.hidden = true; list.innerHTML = ''; items = []; sel = -1; showingRecent = false; ghostOff(); }
  function choose(i) {
    if (i < 0 || i >= items.length) return;
    var it = items[i], typed = addressParts(lastQ), q0 = lastQ;
    close();
    clearTimeout(timer);
    if (ctrl) ctrl.abort();                           // lookups still out can't reopen the list
    spin.hidden = true;
    // The street of a typed house number no map source has (new or private
    // addresses): keep the number in the name, start mid-street for now, and ask
    // for a click on the house - that pin is then remembered under this name.
    var approx = !!(typed && typed.core && !/^\s*\d/.test(it.label) && sameStreet(q0, it.label));
    var label = approx ? q0.match(/^\s*(\d+[a-z]?)/i)[1] + ' ' + it.label : it.label;
    lastQ = label;
    pinHint(approx);
    function pick(p) {
      if (!approx) saveRecent(p);
      wrPicked(p.lat, p.lng, label, approx ? 17 : 0);   // close enough to click the house
    }
    if (isFinite(it.lat) && isFinite(it.lng)) { pick(it); return; }
    // an Esri suggestion carries no point yet: show its text now, pin it when the
    // lookup answers (~0.2 s; usually already fetched while it was highlighted).
    // Planning before then still works: the server geocodes the same text.
    input.value = label;
    resolve(it).then(function (p) {
      if (!p || input.value !== label) return;        // retyped meanwhile
      pick(p);
    });
  }
  var hint = document.getElementById('loc-hint'), hintText = hint ? hint.textContent : '';
  function pinHint(on) {
    if (!hint) return;
    hint.textContent = on ? 'That house number isn\u2019t on the map yet, so this starts mid-street. ' +
                            'Click your house on the map to pin it exactly \u2014 it\u2019s remembered for next time.'
                          : hintText;
    hint.classList.toggle('hint-warn', !!on);
  }
  // a map click on a typed address's house (map.js keeps the address as its name):
  // remembered, so next time the address comes up at once, at the door
  window.addEventListener('wr:pinned', function (e) {
    if (e.detail) { saveRecent(e.detail); pinHint(false); }
  });

  // Esri World Geocoding: suggestions in ~0.2 s that know house numbers OSM and the
  // Census miss. A suggestion is text + a key; its point comes from a second call.
  var ESRI = 'https://geocode.arcgis.com/arcgis/rest/services/World/GeocodeServer';
  var ESRI_KEY = input.getAttribute('data-esri-key') || '';
  var resolved = {};                  // magicKey -> Promise of {label, lat, lng} | null
  function esriLabel(t) { return String(t || '').replace(/,\s*USA$/, ''); }
  function esriSuggest(q, opts) {
    var a = area();
    var url = ESRI + '/suggest?f=json&maxSuggestions=6&text=' + encodeURIComponent(q) +
              (a && a.local ? '&location=' + a.lng.toFixed(3) + ',' + a.lat.toFixed(3) : '') +
              (ESRI_KEY ? '&token=' + encodeURIComponent(ESRI_KEY) : '');
    return fetch(url, opts).then(function (r) { return r.ok ? r.json() : Promise.reject(new Error('esri ' + r.status)); })
      .then(function (d) {
        if (!d || d.error || !Array.isArray(d.suggestions)) return Promise.reject(new Error('esri'));
        var seen = {};
        return d.suggestions.filter(function (s) { return s.text && !s.isCollection; })
          .map(function (s) { return { label: esriLabel(s.text), key: s.magicKey }; })
          .filter(function (it) { var k = it.label.toLowerCase(); return seen[k] ? false : (seen[k] = 1); });
      });
  }
  function resolve(it) {
    if (isFinite(it.lat) && isFinite(it.lng)) return Promise.resolve(it);
    if (!it.key) return Promise.resolve(null);
    if (!resolved[it.key]) {
      resolved[it.key] = fetch(ESRI + '/findAddressCandidates?f=json&maxLocations=1&magicKey=' +
                               encodeURIComponent(it.key) + '&SingleLine=' + encodeURIComponent(it.label) +
                               (ESRI_KEY ? '&token=' + encodeURIComponent(ESRI_KEY) : ''))
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (d) {
          var c = d && d.candidates && d.candidates[0];
          return c && c.location ? { label: it.label, lat: +c.location.y, lng: +c.location.x } : null;
        })
        .catch(function () { delete resolved[it.key]; return null; });
    }
    return resolved[it.key];
  }

  // Inline completion: when the top suggestion begins with exactly what's typed, the
  // rest of it shows in grey after the cursor; Tab or → takes it (Enter does too).
  var ghost = document.createElement('div');
  ghost.className = 'ac-ghost';
  ghost.setAttribute('aria-hidden', 'true');
  var gTyped = document.createElement('span'), gRest = document.createElement('span');
  gTyped.className = 'ac-ghost-typed'; gRest.className = 'ac-ghost-rest';
  ghost.appendChild(gTyped); ghost.appendChild(gRest);
  ghost.hidden = true;
  holder.appendChild(ghost);
  var ghostOn = false;
  function ghostOff() { ghost.hidden = true; ghostOn = false; }
  // what's left of `label` after the typed text `v`, read loosely (any case; the
  // label's commas may be left out: "5205 kingston ave lis" continues as
  // "le, IL, 60532"), or '' when the label doesn't start with it
  function continues(label, v) {
    var i = 0, j = 0, L = label.toLowerCase(), V = v.toLowerCase();
    while (i < V.length && j < L.length) {
      if (V[i] === L[j]) { i++; j++; }
      else if (L[j] === ',' && V[i] === ' ') j++;
      else return '';
    }
    return i === V.length && j < L.length ? label.slice(j) : '';
  }
  function ghostFor() {
    ghostOff();
    var v = input.value, it = items[0];
    if (showingRecent || !it || v.trim().length < 2 || document.activeElement !== input ||
        input.selectionStart !== v.length || input.selectionEnd !== v.length) return;
    var rest = continues(it.label, v);
    if (!rest) return;
    if (!it.recent && !where(it, v)) return;        // no guessing a stranger's street far away
    var cs = getComputedStyle(input);
    ['fontFamily', 'fontSize', 'fontWeight', 'letterSpacing', 'lineHeight', 'paddingLeft',
     'paddingRight', 'paddingTop', 'paddingBottom', 'borderLeftWidth', 'borderTopWidth',
     'borderRightWidth', 'borderBottomWidth', 'boxSizing'].forEach(function (k) { ghost.style[k] = cs[k]; });
    ghost.style.left = input.offsetLeft + 'px'; ghost.style.top = input.offsetTop + 'px';
    ghost.style.width = input.offsetWidth + 'px'; ghost.style.height = input.offsetHeight + 'px';
    gTyped.textContent = v;
    gRest.textContent = rest;
    ghost.hidden = false;
    if (input.scrollLeft > 0) { ghost.hidden = true; return; }   // text scrolled: can't line up
    ghostOn = true;
    if (sel < 0) { sel = 0; render(lastQ); }          // the guess is what Enter takes
  }

  // the label with the typed words in bold, built from DOM nodes (no innerHTML)
  function labelNode(label, toks) {
    var frag = document.createDocumentFragment(), l = norm(label), marks = [];
    toks.forEach(function (t) { var at = wordAt(l, t); if (at !== -1) marks.push([at, at + t.length]); });
    marks.sort(function (a, b) { return a[0] - b[0]; });
    var pos = 0;
    marks.forEach(function (m) {
      if (m[0] < pos) return;
      if (m[0] > pos) frag.appendChild(document.createTextNode(label.slice(pos, m[0])));
      var b = document.createElement('b');
      b.textContent = label.slice(m[0], m[1]);
      frag.appendChild(b);
      pos = m[1];
    });
    frag.appendChild(document.createTextNode(label.slice(pos)));
    return frag;
  }
  function render(q) {
    list.innerHTML = '';
    if (!items.length) { list.hidden = true; return; }
    var toks = showingRecent ? [] : tokens(q || '');
    if (showingRecent) {
      var hd = document.createElement('li');
      hd.className = 'ac-head';
      hd.textContent = 'Recent starts';
      list.appendChild(hd);
    }
    items.forEach(function (it, i) {
      var li = document.createElement('li');
      li.setAttribute('role', 'option');
      li.appendChild(labelNode(it.label, toks));
      if (it.recent && !showingRecent) {
        var tag = document.createElement('span');
        tag.className = 'ac-tag';
        tag.textContent = 'recent';
        li.appendChild(tag);
      }
      if (i === sel) { li.className = 'sel'; li.setAttribute('aria-selected', 'true'); }
      li.addEventListener('mousedown', function (e) { e.preventDefault(); choose(i); });
      list.appendChild(li);
    });
    list.hidden = false;
  }
  // A typed house number that no suggestion has (OSM often lacks suburban house
  // numbers): say so, so the rider picks the street knowingly or drops a pin.
  function addressHint(q, data) {
    var m = /^\s*(\d+[a-z]?)\s+\S/i.exec(q);
    if (!m) return;
    var num = m[1].toLowerCase();
    if (data.some(function (it) {
      var lead = /^\s*(\d+[a-z]?)\b/i.exec(it.label);
      return lead && lead[1].toLowerCase() === num;
    })) return;
    var li = document.createElement('li');
    li.className = 'ac-hint';
    li.textContent = data.length
      ? 'No exact match for house number ' + m[1] + ' — pick the street, or click the map to drop a pin at your door.'
      : 'Can’t find that address — try adding the town, or click the map to drop a pin at your door.';
    list.appendChild(li);
    list.hidden = false;
  }
  function showRecent() {
    var r = loadRecent();
    if (!r.length) return;
    items = r; sel = -1; showingRecent = true;
    render('');
  }

  // Suggestions come from two places at once, shown as soon as either answers:
  //  - Photon, asked straight from the browser (it allows that, and the public
  //    server refuses our host, so this is what makes type-ahead work at all);
  //  - our /suggest, which adds US house numbers OpenStreetMap lacks (Census).
  var PHOTON = 'https://photon.komoot.io/api';
  var DIRS = /^(n|s|e|w|ne|nw|se|sw|north|south|east|west|northeast|northwest|southeast|southwest)$/;
  function photonLabel(p) {
    var primary = p.street ? (p.housenumber ? p.housenumber + ' ' + p.street : p.street) : p.name;
    var parts = [primary, p.city || p.town || p.village || p.district || p.county,
                 p.state, p.country || p.countrycode], out = [];
    parts.forEach(function (x) {
      if (x && (!out.length || out[out.length - 1].toLowerCase() !== String(x).toLowerCase())) out.push(x);
    });
    return out.join(', ');
  }
  function fromPhoton(data) {
    var seen = {}, out = [];
    ((data && data.features) || []).forEach(function (f) {
      var c = f.geometry && f.geometry.coordinates, label = photonLabel(f.properties || {});
      if (!c || !label || seen[label.toLowerCase()]) return;
      seen[label.toLowerCase()] = 1;
      var p = f.properties || {};
      out.push({ label: label, lat: c[1], lng: c[0],
                 street: p.street || p.name, city: p.city || p.town || p.village,
                 state: p.state, cc: (p.countrycode || '').toUpperCase(),
                 bare: !p.housenumber && !!(p.street || p.osm_key === 'highway') });
    });
    return out;
  }
  // "12 harbor point ln" -> {num: '7', core: 'harbor'} (the house number and the
  // street's name word), or null when the text doesn't start with a house number.
  function addressParts(q) {
    var m = /^\s*(\d+[a-z]?)\s+(.*)$/i.exec(q);
    if (!m) return null;
    var words = norm(m[2]).split(/[^a-z0-9]+/).filter(function (w) { return w && !DIRS.test(w); });
    return { num: m[1].toLowerCase(), core: words[0] || '' };
  }
  // Street words, as geocode.same_street reads them: no house number or directions,
  // St/Ln/Ave... spelled out.
  var ABBR = { st: 'street', ave: 'avenue', av: 'avenue', rd: 'road', ln: 'lane', dr: 'drive',
               ct: 'court', blvd: 'boulevard', pl: 'place', cir: 'circle', ter: 'terrace',
               pkwy: 'parkway', hwy: 'highway', trl: 'trail' };
  var SUFFIX = /^(street|avenue|road|lane|drive|court|boulevard|way|place|circle|terrace|parkway|highway|trail)$/;
  function streetWords(text, dropNum) {
    var w = norm(text).split(/[^a-z0-9]+/).filter(Boolean);
    if (dropNum && w.length && /^\d+[a-z]?$/.test(w[0])) w = w.slice(1);
    return w.filter(function (x) { return !DIRS.test(x); }).map(function (x) { return ABBR[x] || x; });
  }
  // the typed street words match the label's street, in order (see same_street)
  function sameStreet(q, label) {
    var typed = streetWords(q, true), street = streetWords(label.split(',')[0], true), i = 0;
    if (!typed.length) return true;
    for (var k = 0; k < typed.length; k++) {
      if (i === street.length) break;
      if (street[i].indexOf(typed[k]) === 0) { i++; continue; }
      if (i && street.slice(i).every(function (x) { return SUFFIX.test(x); })) break;
      return false;
    }
    return i > 0;
  }
  // the suggestion IS the address typed: same house number, on the typed street
  function isExact(it, q) {
    var a = addressParts(q);
    if (!a || !a.core) return false;
    var lead = /^\s*(\d+[a-z]?)\s/i.exec(it.label);
    return !!lead && lead[1].toLowerCase() === a.num && sameStreet(q, it.label);
  }
  function near(a, b) {
    return isFinite(a.lat) && isFinite(b.lat) && Math.abs(a.lat - b.lat) < 0.0004 && Math.abs(a.lng - b.lng) < 0.0005;
  }
  function sameLabel(a, b) { return words(a).join(' ') === words(b).join(' '); }
  // exact addresses first (either source), then the rest, without repeats
  function merge(q, lists) {
    var all = [].concat.apply([], lists), out = [];
    function rank(it) { return it.recent ? -1 : isExact(it, q) ? (where(it, q) ? 0 : 1) : 2; }
    all.sort(function (a, b) { return rank(a) - rank(b); });
    all.forEach(function (it) {
      if (out.some(function (o) {
        return sameLabel(o.label, it.label) || (near(o, it) && isExact(o, q) === isExact(it, q));
      })) return;
      out.push(it);
    });
    return out.slice(0, 7);
  }
  // A match is "the one" only where the rider is looking (area(): the zoomed-in
  // map or their last start), or in a town they typed. Otherwise "12 harbor point" with the
  // map on the whole country would pre-pick a stranger's house in Oklahoma.
  function where(it, q) {
    var c = area();
    if (c && c.local && Math.abs(c.lat - it.lat) < 0.7 &&
        Math.abs(c.lng - it.lng) < 0.7 / Math.max(0.2, Math.cos(c.lat * Math.PI / 180))) return true;
    // a town typed (the last word may be half-typed: "...ave lis" for Lisle)
    var town = (it.label.split(',')[1] || '').trim(), typed = tokens(q), last = typed[typed.length - 1] || '';
    var tw = tokens(town);
    return tw.length > 0 && tw.every(function (w, k) {
      return typed.indexOf(w) !== -1 || (k === tw.length - 1 && last.length >= 3 && w.indexOf(last) === 0);
    });
  }
  function show(q, data) {
    items = data; showingRecent = false;
    // the top suggestion is the address typed, where the rider is looking:
    // highlight it, so Enter takes it
    // - but only when it's the one such match ("1004 w cla" is Clark or Clay)
    var hits = data.filter(function (it) { return isExact(it, q) && where(it, q); });
    var mine = data.filter(function (it) { return it.recent; });
    sel = (mine.length === 1 && mine[0] === data[0]) ||
          (!mine.length && hits.length === 1 && hits[0] === data[0]) ? 0 : -1;
    render(q);
    addressHint(q, data);
    ghostFor();
    if (sel >= 0) resolve(items[sel]);                // so Enter pins it at once
    // the top Esri suggestion has no point yet: fetch it (~0.2 s), then decide
    // again whether it's near enough to highlight and guess
    var top = data[0];
    if (top && !isFinite(top.lat) && top.key) resolve(top).then(function (p) {
      if (!p || items[0] !== top || lastQ !== q) return;
      top.lat = p.lat; top.lng = p.lng;
      if (sel < 0 && (isExact(top, q) || continues(top.label, input.value)) && where(top, q) &&
          !data.some(function (it, k) { return k && isExact(it, q) && where(it, q); })) {
        sel = 0; render(q); addressHint(q, data);
      }
      ghostFor();
    });
  }

  // the area the rider is looking at as a Photon bbox (minLon,minLat,maxLon,maxLat),
  // or '' when there's none yet
  function viewBox() {
    var c = area();
    if (!c || !c.local) return '';
    var dlat = 0.6, dlng = 0.6 / Math.max(0.2, Math.cos(c.lat * Math.PI / 180));
    return [c.lng - dlng, c.lat - dlat, c.lng + dlng, c.lat + dlat]
      .map(function (v) { return v.toFixed(3); }).join(',');
  }
  function clean(list) {                // drop the fields only lookups use
    return list.map(function (it) {
      var o = { label: it.label, lat: it.lat, lng: it.lng };
      if (it.recent) o.recent = true;
      if (it.key) o.key = it.key;
      return o;
    });
  }

  function lookup(q) {
    if (ctrl) ctrl.abort();
    ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
    var opts = ctrl ? { signal: ctrl.signal } : undefined;
    var b = bias(), key = norm(q) + '|' + b, box = viewBox(), addr = addressParts(q);
    var qs = b ? '&lat=' + b.split(',')[0] + '&lng=' + b.split(',')[1] : '';
    // what to look for near the map: the street part of an address ("12 harbor po" ->
    // "harbor po"; the leading number throws Photon off), else the text itself
    var localQ = addr ? q.replace(/^\s*\d+[a-z]?\s+/i, '') : q;
    var got = { esri: null, local: null, photon: null, server: null, census: null };
    var pending = 1;
    spin.hidden = false;
    function arrive(which, data) {
      got[which] = Array.isArray(data) ? data : [];
      pending--;
      // Esri answers first; the older sources are asked only when it fails, finds
      // nothing, or lacks a typed house number (then Census may know it)
      if (which === 'esri' && (!got.esri.length || (addr && addr.core &&
          !got.esri.some(function (it) { return isExact(it, q); })))) fallback();
      // an address whose house number OSM lacks: hand the nearby street we found to
      // the server, which asks the US Census for that exact number on it
      if (which === 'local' && addr && addr.core) {
        var st = got.local.filter(function (it) {
          return it.bare && it.cc === 'US' && it.state && sameStreet(q, it.street || '');
        })[0];
        if (st && !(got.server || []).some(function (it) { return isExact(it, q); })) {
          pending++;
          fetch('/suggest?q=' + encodeURIComponent(q) + qs +
                '&street=' + encodeURIComponent(st.street) + '&city=' + encodeURIComponent(st.city || '') +
                '&state=' + encodeURIComponent(st.state) + '&cc=US', opts)
            .then(function (r) { return r.ok ? r.json() : []; })
            .then(function (d) {             // only the exact address; the rest repeats
              arrive('census', (Array.isArray(d) ? d : []).filter(function (it) { return isExact(it, q); }));
            })
            .catch(failed('census'));
        }
      }
      var merged = clean(merge(q, [recentMatches(q), got.esri || [], got.census || [], got.local || [],
                                   got.server || [], got.photon || []]));
      if (!pending) cache[key] = merged.filter(function (it) { return !it.recent; });
      if (q !== lastQ) return;                         // a newer keystroke owns the list
      if (!pending) spin.hidden = true;
      if (!merged.length && (pending || items.length)) return;   // keep the narrowed list
      show(q, merged);
    }
    function failed(which) {
      return function (e) { if (!e || e.name !== 'AbortError') arrive(which, []); };
    }
    function photon(text, extra, which) {
      fetch(PHOTON + '?q=' + encodeURIComponent(text) + '&limit=6&lang=en' + extra, opts)
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (d) { arrive(which, fromPhoton(d)); })
        .catch(failed(which));
    }
    function fallback() {
      pending += 2 + (box && localQ.length >= 3 ? 1 : 0);
      photon(q, b ? '&lat=' + b.split(',')[0] + '&lon=' + b.split(',')[1] : '', 'photon');
      if (box && localQ.length >= 3) photon(localQ, '&bbox=' + box, 'local');
      fetch('/suggest?q=' + encodeURIComponent(q) + qs, opts)
        .then(function (r) { return r.ok ? r.json() : []; })
        .then(function (d) { arrive('server', d); })
        .catch(failed('server'));
    }
    esriSuggest(q, opts).then(function (d) { arrive('esri', d); }).catch(failed('esri'));
  }

  input.addEventListener('input', function () {
    var q = input.value.trim();
    lastQ = q;
    clearPicked();
    clearTimeout(timer);
    ghostOff();
    pinHint(false);
    // Skip anything that looks like a lat,lng pair (two numbers split by a comma).
    // House-number addresses ("123 Main St") are NOT skipped.
    if (/^[-+]?\d{1,3}(\.\d+)?\s*,\s*[-+]?\d{1,3}(\.\d+)?/.test(q)) { close(); spin.hidden = true; return; }
    if (q.length < 2) {
      spin.hidden = true;
      if (ctrl) ctrl.abort();
      close();
      if (!q) showRecent();
      return;
    }
    if (showingRecent) close();                       // typing replaces the recents
    var cached = fromCache(q) || [], mine = recentMatches(q);
    if (mine.length || cached.length) show(q, clean(merge(q, [mine, cached])));   // instant
    if (cache[norm(q) + '|' + bias()]) { spin.hidden = true; return; }   // exact hit: done
    timer = setTimeout(function () { lookup(q); }, DEBOUNCE_MS);
  });

  // Clicking into a filled field selects it (typing replaces it) and offers recents.
  input.addEventListener('focus', function () {
    if (input.value) input.select();
    showRecent();
  });

  input.addEventListener('keydown', function (e) {
    if (list.hidden || !items.length) return;
    if (ghostOn && (e.key === 'Tab' || e.key === 'ArrowRight') && !e.shiftKey) { e.preventDefault(); choose(0); }
    else if (e.key === 'ArrowDown') { e.preventDefault(); sel = Math.min(sel + 1, items.length - 1); ghostOff(); render(lastQ); resolve(items[sel]); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); sel = Math.max(sel - 1, 0); ghostOff(); render(lastQ); resolve(items[sel]); }
    else if (e.key === 'Enter' && sel >= 0) { e.preventDefault(); choose(sel); }
    else if (e.key === 'Escape') { close(); }
  });

  input.addEventListener('blur', function () { setTimeout(close, 120); });
})();

// Warm the road lookup (speed limits, route numbers, bike markings) for the ride
// being set up, so pressing Plan doesn't wait on OpenStreetMap: the server starts
// it in the background and a plan joins it or finds it cached. Fired for the
// picked start (or the map's area once zoomed in to town level) and the distance,
// at most once per ~5 km area / ~5 mi distance step, after things settle.
(function () {
  var dist = document.getElementById('distance');
  if (!dist || !window.fetch) return;
  var pLat = document.getElementById('picked_lat'), pLng = document.getElementById('picked_lng');
  var timer = null, last = '';
  function where() {
    var lat = parseFloat(pLat && pLat.value), lng = parseFloat(pLng && pLng.value);
    if (isFinite(lat) && isFinite(lng)) return { lat: lat, lng: lng, exact: true };
    var zoom = window.wrMapZoom && window.wrMapZoom();
    var c = window.wrMapCenter && window.wrMapCenter();
    return (c && zoom >= 10) ? { lat: c.lat, lng: c.lng } : null;
  }
  function send() {
    var p = where(), d = parseFloat(dist.value);
    if (!p || !(d > 0)) return;
    var unit = document.querySelector('input[name="unit"]:checked');
    var km = d * (unit && unit.value === 'km' ? 1 : 1.609344);
    // a picked start also warms its wind forecast, which is keyed to the exact point
    var key = (p.exact ? p.lat.toFixed(4) + ',' + p.lng.toFixed(4)
                       : (p.lat / 0.05).toFixed(0) + ',' + (p.lng / 0.05).toFixed(0))
              + ',' + Math.round(km / 8);
    if (key === last) return;
    last = key;
    fetch('/prefetch', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                         body: JSON.stringify({ lat: p.lat, lng: p.lng, km: km, exact: !!p.exact }) })
      .catch(function () {});
  }
  function soon() { clearTimeout(timer); timer = setTimeout(send, 900); }
  window.addEventListener('wr:moved', soon);
  window.addEventListener('wr:picked', soon);
  dist.addEventListener('change', soon);
  document.querySelectorAll('input[name="unit"]').forEach(function (r) { r.addEventListener('change', soon); });
  document.querySelectorAll('.chip[data-dist]').forEach(function (c) { c.addEventListener('click', soon); });
})();
