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

// A fresh form opens on this browser's last start (the last plan's start, else the
// last suggestion picked), not the stock default. Saved only in this browser, so each
// rider gets their own. Runs before map.js, which then centres on it with the pin.
(function () {
  var loc = document.getElementById('location');
  var pLat = document.getElementById('picked_lat'), pLng = document.getElementById('picked_lng');
  var pLabel = document.getElementById('picked_label');
  if (!loc || !pLat || !pLng || !loc.hasAttribute('data-fresh') || pLat.value) return;
  var last = null, recent = [];
  try {
    last = JSON.parse(localStorage.getItem('windroute:last-start') || 'null');
    recent = JSON.parse(localStorage.getItem('windroute:recent-starts') || '[]');
    if (!Array.isArray(recent)) recent = [];
  } catch (e) { return; }
  var pick = null;
  if (last && isFinite(last.lat) && isFinite(last.lng)) {
    var lat = +last.lat, lng = +last.lng, label = last.label;
    if (!label) recent.some(function (r) {       // a plan saved before labels were kept
      if (Math.abs(r.lat - lat) < 0.0015 && Math.abs(r.lng - lng) < 0.002) { label = r.label; return true; }
    });
    pick = { lat: lat, lng: lng, label: label || lat.toFixed(5) + ', ' + lng.toFixed(5) };
  } else if (recent[0] && isFinite(recent[0].lat) && recent[0].label) {
    pick = recent[0];
  }
  if (!pick) return;
  pLat.value = pick.lat; pLng.value = pick.lng; loc.value = pick.label;
  if (pLabel) pLabel.value = pick.label;
  // first click selects it all, so typing a different start just replaces it
  loc.addEventListener('focus', function once() {
    loc.removeEventListener('focus', once);
    if (loc.value === pick.label) setTimeout(function () { loc.select(); }, 0);
  });
})();

// Tell the map a start point was chosen in the panel (suggestion / my location).
function wrPicked(lat, lng, label) {
  var f = function (id, v) { var el = document.getElementById(id); if (el) el.value = v; };
  f('picked_lat', lat); f('picked_lng', lng); f('picked_label', label); f('location', label);
  try { window.dispatchEvent(new CustomEvent('wr:picked', { detail: { lat: +lat, lng: +lng } })); } catch (e) {}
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

// Start-time field: default to the current local hour (matching what "now" means)
// and let the "Set to now" link reset it.
(function () {
  var start = document.getElementById('start');
  if (!start) return;
  function localNowHour() {
    var d = new Date();
    d.setMinutes(0, 0, 0);                              // round to the hour
    var local = new Date(d.getTime() - d.getTimezoneOffset() * 60000);
    return local.toISOString().slice(0, 16);           // 'YYYY-MM-DDTHH:MM' (local)
  }
  if (!start.value) start.value = localNowHour();
  var btn = document.getElementById('nowbtn');
  if (btn) btn.addEventListener('click', function () { start.value = localNowHour(); });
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

  var RECENT_KEY = 'windroute:recent-starts', RECENT_MAX = 5, DEBOUNCE_MS = 120;
  var cache = {};                     // 'query|lat,lng' -> items
  var items = [], sel = -1, timer = null, lastQ = '', ctrl = null, showingRecent = false;

  function loadRecent() {
    try { var r = JSON.parse(localStorage.getItem(RECENT_KEY) || '[]'); return Array.isArray(r) ? r : []; }
    catch (e) { return []; }
  }
  function saveRecent(it) {
    if (!it || !it.label || /^[-\d]/.test(it.label)) return;    // skip raw lat,lng pins
    var r = loadRecent().filter(function (x) { return x.label !== it.label; });
    r.unshift({ label: it.label, lat: +it.lat, lng: +it.lng });
    try { localStorage.setItem(RECENT_KEY, JSON.stringify(r.slice(0, RECENT_MAX))); } catch (e) {}
  }

  function norm(s) { return s.toLowerCase().normalize('NFD').replace(/[̀-ͯ]/g, ''); }
  function tokens(q) { return norm(q).split(/[\s,]+/).filter(Boolean); }
  // where token t starts a word in normalized label l (-1 if nowhere), so "p"
  // matches "Park" but not "carPenter"
  function wordAt(l, t) {
    for (var at = l.indexOf(t); at !== -1; at = l.indexOf(t, at + 1)) {
      if (at === 0 || !/[a-z0-9]/.test(l.charAt(at - 1))) return at;
    }
    return -1;
  }
  function matches(label, toks) {
    var l = norm(label);
    return toks.every(function (t) { return wordAt(l, t) !== -1; });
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

  function close() { list.hidden = true; list.innerHTML = ''; items = []; sel = -1; showingRecent = false; }
  function choose(i) {
    if (i < 0 || i >= items.length) return;
    var it = items[i];
    saveRecent(it);
    wrPicked(it.lat, it.lng, it.label);
    close();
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
  function near(a, b) { return Math.abs(a.lat - b.lat) < 0.0004 && Math.abs(a.lng - b.lng) < 0.0005; }
  // exact addresses first (either source), then the rest, without repeats
  function merge(q, lists) {
    var all = [].concat.apply([], lists), out = [];
    function rank(it) { return it.recent ? -1 : isExact(it, q) ? (where(it, q) ? 0 : 1) : 2; }
    all.sort(function (a, b) { return rank(a) - rank(b); });
    all.forEach(function (it) {
      if (out.some(function (o) {
        return o.label.toLowerCase() === it.label.toLowerCase() || (near(o, it) && isExact(o, q) === isExact(it, q));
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
    var town = (it.label.split(',')[1] || '').trim(), typed = tokens(q);
    var words = tokens(town);
    return words.length > 0 && words.every(function (w) { return typed.indexOf(w) !== -1; });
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
    var got = { local: null, photon: null, server: null, census: null };
    var pending = 2 + (box && localQ.length >= 3 ? 1 : 0);
    spin.hidden = false;
    function arrive(which, data) {
      got[which] = Array.isArray(data) ? data : [];
      pending--;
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
      var merged = clean(merge(q, [recentMatches(q), got.census || [], got.local || [],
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
    photon(q, b ? '&lat=' + b.split(',')[0] + '&lon=' + b.split(',')[1] : '', 'photon');
    if (box && localQ.length >= 3) photon(localQ, '&bbox=' + box, 'local');
    fetch('/suggest?q=' + encodeURIComponent(q) + qs, opts)
      .then(function (r) { return r.ok ? r.json() : []; })
      .then(function (d) { arrive('server', d); })
      .catch(failed('server'));
  }

  input.addEventListener('input', function () {
    var q = input.value.trim();
    lastQ = q;
    clearPicked();
    clearTimeout(timer);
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
    if (e.key === 'ArrowDown') { e.preventDefault(); sel = Math.min(sel + 1, items.length - 1); render(lastQ); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); sel = Math.max(sel - 1, 0); render(lastQ); }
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
