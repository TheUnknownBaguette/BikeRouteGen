// The full-screen map behind both pages (static file so the CSP can stay
// script-src 'self').
//  - Plan form: click the map (or pick a suggestion / "my location") to set the
//    start; the map follows the location field.
//  - Results: every route on one map. Selecting a route (its card, its line, the
//    compare table, or arrow keys; swiping the carousel on phones) highlights it,
//    fits the map to it, adds direction-of-travel arrows, and shows its elevation
//    profile — hovering the profile tracks the point on the map.
//  - Wind along the selected route: a badge per section (~2 mi) with an arrow for
//    where the wind is blowing when you get there, colored by how it hits you
//    (head / cross / tail), plus the same as a strip under the elevation profile.
//  - Shared link (/share#...): the same view, decoded from the link by share.js.
(function () {
  if (typeof L === "undefined") return;                 // Leaflet failed to load
  var mapEl = document.getElementById("map");
  if (!mapEl) return;

  // Basemaps (all keyless): a clean muted OSM map (inverted into a dark map in
  // dark mode), CyclOSM — bike lanes, paths and surfaces drawn right on the map —
  // and OpenTopoMap for terrain. The choice is remembered per browser.
  var OSM_ATTRIB = '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors';
  var BASEMAPS = {
    map: { label: "Map", url: "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
           opts: { maxZoom: 19, attribution: OSM_ATTRIB } },
    cycling: { label: "Cycling", url: "https://{s}.tile-cyclosm.openstreetmap.fr/cyclosm/{z}/{x}/{y}.png",
           opts: { maxZoom: 20, subdomains: "abc", attribution: OSM_ATTRIB +
             ' · <a href="https://www.cyclosm.org">CyclOSM</a> hosted by <a href="https://openstreetmap.fr">OSM France</a>' } },
    topo: { label: "Topo", url: "https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png",
           opts: { maxZoom: 17, subdomains: "abc", attribution: OSM_ATTRIB +
             ' · <a href="https://opentopomap.org">OpenTopoMap</a> (<a href="https://creativecommons.org/licenses/by-sa/3.0/">CC-BY-SA</a>)' } }
  };
  var BASE_KEY = "windroute:basemap";
  var LAST_KEY = "windroute:last-start";

  function store(key, val) { try { localStorage.setItem(key, JSON.stringify(val)); } catch (e) {} }
  function load(key) { try { return JSON.parse(localStorage.getItem(key) || "null"); } catch (e) { return null; } }

  // Leaflet bug (1.9.4): pressing, dragging or scrolling the map during a flyTo stops
  // it at an in-between zoom without a "zoomend", so the lines keep the old zoom's
  // shape while the markers (arrows, start pin) have moved on, and the two no longer
  // line up. Say the zoom ended whenever a flight is cut short, so the lines redraw.
  // And the other way round: when the page stutters through a flight between equal
  // zooms, no frame changes the zoom, so no "zoom" is sent and the markers and tiles
  // stay behind while the lines move. Send one as every flight ends.
  function finishStoppedFlights(map) {
    var flying = false, flyTo = map.flyTo, stop = map._stop;
    map.flyTo = function () {
      flyTo.apply(map, arguments);               // stops any earlier flight first
      flying = true;
      return map;
    };
    map.on("zoomend", function () {
      if (flying) { flying = false; map.fire("zoom"); }
    });
    map._stop = function () {
      stop.call(map);
      if (flying) { flying = false; map.fire("zoom"); map._moveEnd(true); }
      return map;
    };
  }

  function makeMap(zoomPos) {
    // phones: half zoom steps, so a route fills the small map instead of dropping a level
    var map = L.map(mapEl, { zoomControl: false, scrollWheelZoom: true,
      zoomSnap: window.matchMedia("(max-width: 900px)").matches ? 0.5 : 1 });
    finishStoppedFlights(map);
    L.control.zoom({ position: zoomPos }).addTo(map);
    var current = BASEMAPS[load(BASE_KEY)] ? load(BASE_KEY) : "map";
    var layer = null, buttons = {};
    function use(key) {
      if (layer) map.removeLayer(layer);
      var b = BASEMAPS[key];
      layer = L.tileLayer(b.url, b.opts).addTo(map);
      mapEl.setAttribute("data-basemap", key);
      Object.keys(buttons).forEach(function (k) { buttons[k].setAttribute("aria-pressed", k === key ? "true" : "false"); });
      current = key;
      store(BASE_KEY, key);
    }
    var Switcher = L.Control.extend({
      onAdd: function () {
        // wide screens show the choices as a bar; phones fold them behind one button
        var wrap = L.DomUtil.create("div", "layers");
        var toggle = L.DomUtil.create("button", "map-btn layers-btn glass", wrap);
        toggle.type = "button";
        toggle.title = "Map style";
        toggle.setAttribute("aria-label", "Map style");
        toggle.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3 3 8l9 5 9-5zM3 12.5l9 5 9-5M3 17l9 5 9-5"/></svg>';
        function open(on) {
          wrap.classList.toggle("open", on);
          toggle.setAttribute("aria-expanded", on ? "true" : "false");
        }
        open(false);
        L.DomEvent.on(toggle, "click", function (e) { L.DomEvent.stop(e); open(!wrap.classList.contains("open")); });
        // a tap elsewhere only closes the menu (it must not also set a start)
        document.addEventListener("click", function (e) {
          if (!wrap.classList.contains("open") || wrap.contains(e.target)) return;
          open(false);
          if (mapEl.contains(e.target)) { e.stopPropagation(); e.preventDefault(); }
        }, true);
        document.addEventListener("keydown", function (e) {
          if (e.key === "Escape" && wrap.classList.contains("open")) { open(false); toggle.focus(); }
        });
        var box = L.DomUtil.create("div", "basemaps glass", wrap);
        box.setAttribute("role", "group");
        box.setAttribute("aria-label", "Map style");
        Object.keys(BASEMAPS).forEach(function (k) {
          var btn = L.DomUtil.create("button", "", box);
          btn.type = "button";
          btn.textContent = BASEMAPS[k].label;
          L.DomEvent.on(btn, "click", function (e) { L.DomEvent.stop(e); use(k); open(false); });
          buttons[k] = btn;
        });
        L.DomEvent.disableClickPropagation(wrap);
        return wrap;
      }
    });
    new FullScreen({ position: zoomPos, map: map }).addTo(map);
    new Switcher({ position: zoomPos }).addTo(map);
    use(current);
    return map;
  }

  // Phones: the map only gets the top half of the screen under the sheet, so this
  // button (hidden on wide screens by CSS) gives it the whole screen. It pushes a
  // history entry, so the phone's back gesture returns to the panel instead of
  // leaving the page.
  var EXPAND = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"/></svg>';
  var SHRINK = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 4v5H4M15 4v5h5M9 20v-5H4M15 20v-5h5"/></svg>';
  var FullScreen = L.Control.extend({
    onAdd: function () {
      var map = this.options.map, body = document.body, scrollY = 0;
      var btn = L.DomUtil.create("button", "map-btn map-full-btn glass");
      btn.type = "button";
      function label(on) {
        btn.innerHTML = on ? SHRINK : EXPAND;
        btn.setAttribute("aria-pressed", on ? "true" : "false");
        btn.setAttribute("aria-label", on ? "Exit full-screen map" : "Full-screen map");
        btn.title = btn.getAttribute("aria-label");
      }
      function set(on) {
        if (on) scrollY = window.scrollY;
        body.classList.toggle("map-full", on);
        label(on);
        if (!on) window.scrollTo(0, scrollY);
        // the map's box changed size: re-measure (and redraw the profile)
        window.dispatchEvent(new Event("resize"));
        map.invalidateSize();
        document.dispatchEvent(new Event("wr:mapfull"));
      }
      L.DomEvent.on(btn, "click", function (e) {
        L.DomEvent.stop(e);
        if (body.classList.contains("map-full")) {
          if (history.state && history.state.mapFull) history.back(); else set(false);
        } else {
          history.pushState({ mapFull: true }, "");
          set(true);
        }
      });
      window.addEventListener("popstate", function () {
        if (body.classList.contains("map-full")) set(false);
      });
      L.DomEvent.disableClickPropagation(btn);
      label(false);
      return btn;
    }
  });
  function startPin(latlng) {
    return L.marker(latlng, { keyboard: false, zIndexOffset: 1000,
      icon: L.divIcon({ className: "", html: '<div class="start-pin"></div>', iconSize: [18, 18], iconAnchor: [9, 9] }) });
  }
  function svPopupHtml(lat, lng) {
    var sv = "https://www.google.com/maps/@?api=1&map_action=pano&viewpoint=" + lat.toFixed(6) + "," + lng.toFixed(6);
    var osm = "https://www.openstreetmap.org/?mlat=" + lat.toFixed(6) + "&mlon=" + lng.toFixed(6) +
      "#map=17/" + lat.toFixed(5) + "/" + lng.toFixed(5);
    return '<div style="font-size:13px; line-height:1.8">' +
      '<a href="' + sv + '" target="_blank" rel="noopener">Street View here ↗</a><br>' +
      '<a href="' + osm + '" target="_blank" rel="noopener">Open in OpenStreetMap ↗</a></div>';
  }

  var dataEl = document.getElementById("route-data");
  if (dataEl) {
    var payload;
    try { payload = JSON.parse(dataEl.textContent || "{}"); } catch (e) { payload = null; }
    if (payload) results(payload, 0, true);
  } else if (document.getElementById("share-root")) {
    if (!window.wrShare) return;
    // a different share link pasted into the same tab only changes the #fragment
    window.addEventListener("hashchange", function () { location.reload(); });
    window.wrShare.decode(location.hash).then(function (p) {
      window.wrShare.renderPanel(p);
      results(p, p.selected);
    }).catch(function () {
      window.wrShare.showError();
      makeMap("topleft").setView([39.5, -96], 4);
    });
  } else planForm();

  // ======================================================== plan form
  function planForm() {
    var map = makeMap("topright");
    // the location field biases its suggestions toward the area on the map, and
    // the form warms the road lookup for it (app.js listens for wr:moved)
    window.wrMapCenter = function () { return map.getCenter(); };
    window.wrMapZoom = function () { return map.getZoom(); };
    function moved() {
      try { window.dispatchEvent(new CustomEvent("wr:moved")); } catch (e) {}
    }
    map.on("moveend", moved);
    var marker = null;
    var tip = document.getElementById("map-tip");
    var loc = document.getElementById("location");
    var pLat = document.getElementById("picked_lat");
    var pLng = document.getElementById("picked_lng");
    var pLabel = document.getElementById("picked_label");

    function setStart(lat, lng, zoom) {
      if (marker) marker.setLatLng([lat, lng]); else marker = startPin([lat, lng]).addTo(map);
      if (zoom) map.flyTo([lat, lng], Math.max(map.getZoom(), zoom), { duration: 0.8 });
      if (tip) tip.style.display = "none";
    }

    var lat0 = parseFloat(pLat && pLat.value), lng0 = parseFloat(pLng && pLng.value);
    var last = load(LAST_KEY);
    if (isFinite(lat0) && isFinite(lng0)) { map.setView([lat0, lng0], 12); setStart(lat0, lng0); }
    else if (last && isFinite(last.lat)) map.setView([last.lat, last.lng], 11);
    else map.setView([39.5, -96], 4);                    // continental US
    moved();                                             // the opening view counts too

    // club mode: the start is one of the club's start points, picked in the form,
    // or "Your address" (value "own"), which opens the address search + map clicks
    var clubStarts = document.querySelectorAll('input[name="club_start"]');
    function ownStart() {
      var r = document.querySelector('input[name="club_start"]:checked');
      return !clubStarts.length || (r && r.value === "own");
    }
    if (clubStarts.length) {
      var addr = document.getElementById("club-address");
      var ownBox = document.getElementById("own-start");
      clubStarts.forEach(function (r) {
        r.addEventListener("change", function () {
          if (!r.checked) return;
          var own = r.value === "own";
          if (ownBox) ownBox.hidden = !own;
          if (addr) addr.hidden = own;
          if (own) {                       // start over from the address box
            pLat.value = ""; pLng.value = ""; pLabel.value = ""; loc.value = "";
            loc.focus();
            return;
          }
          pLat.value = r.dataset.lat; pLng.value = r.dataset.lng;
          if (addr) addr.textContent = r.dataset.address || "";
          setStart(+r.dataset.lat, +r.dataset.lng, 13);
          try { window.dispatchEvent(new CustomEvent("wr:picked", { detail: null })); } catch (e) {}
        });
      });
      if (isFinite(lat0)) map.setView([lat0, lng0], 13);
    }

    map.on("click", function (e) {
      if (!ownStart()) return;                // a club start is picked: clicks don't move it
      var lat = e.latlng.lat, lng = e.latlng.lng;
      // A street address in the box (one the geocoders only know to the street, say)
      // and a click near it: the click pins that address at the door, keeping its
      // name. Anything else, or a click far away, is a plain lat,lng pin.
      var typed = (loc.value || "").trim(), here = marker && marker.getLatLng();
      var named = /^\d+[a-z]?\s+[a-z]/i.test(typed) &&
                  (!here || map.distance(here, e.latlng) < 2500);
      var label = named ? typed : lat.toFixed(5) + ", " + lng.toFixed(5);
      loc.value = label;
      pLat.value = lat; pLng.value = lng; pLabel.value = label;
      setStart(lat, lng);
      if (named) {
        try { window.dispatchEvent(new CustomEvent("wr:pinned", { detail: { lat: lat, lng: lng, label: label } })); } catch (err) {}
      }
    });
    // a suggestion picked from the location field, or "use my location"
    window.addEventListener("wr:picked", function (e) {
      if (e.detail) setStart(e.detail.lat, e.detail.lng, e.detail.zoom || 12);
    });
  }

  // ======================================================== results
  function results(payload, firstId, own) {
    var routes = payload.routes || [];
    if (!routes.length) return;
    var unitMi = payload.unit !== "km";
    var mobile = window.matchMedia("(max-width: 900px)");
    // phones: the sheet's first view is just the header and the route cards; the
    // map takes the rest of the screen and everything else is a swipe up
    function sizeStage() {
      var picks = document.querySelector(".sec-picks"), panel = document.querySelector(".panel");
      if (!mobile.matches || !picks || !panel) return;
      var peek = picks.getBoundingClientRect().bottom - panel.getBoundingClientRect().top;
      document.documentElement.style.setProperty("--sheet-peek", Math.round(peek) + "px");
    }
    sizeStage();
    var lastW = window.innerWidth;
    var reduced = window.matchMedia("(prefers-reduced-motion: reduce)");
    var map = makeMap("topleft");
    var showAll = false, selected = -1;
    var arrows = L.layerGroup().addTo(map);
    var windMarks = L.layerGroup().addTo(map);
    var Wr = window.WrWind, field = payload.field, plan = payload.plan || {};
    var hasWind = !!(Wr && field && field.points && field.points.length);
    var windOn = hasWind;
    var t0 = plan.start ? new Date(plan.start) : null;
    var hoverPin = null;

    // per-route cumulative distance (km) for the profile + arrows
    function haversineKm(a, b) {
      var R = 6371, k = Math.PI / 180;
      var dLat = (b[0] - a[0]) * k, dLng = (b[1] - a[1]) * k;
      var s = Math.sin(dLat / 2) * Math.sin(dLat / 2) +
        Math.cos(a[0] * k) * Math.cos(b[0] * k) * Math.sin(dLng / 2) * Math.sin(dLng / 2);
      return 2 * R * Math.asin(Math.min(1, Math.sqrt(s)));
    }
    function bearing(a, b) {
      var k = Math.PI / 180, y = Math.sin((b[1] - a[1]) * k) * Math.cos(b[0] * k);
      var x = Math.cos(a[0] * k) * Math.sin(b[0] * k) - Math.sin(a[0] * k) * Math.cos(b[0] * k) * Math.cos((b[1] - a[1]) * k);
      return (Math.atan2(y, x) / k + 360) % 360;
    }
    routes.forEach(function (r) {
      var d = [0];
      for (var i = 1; i < r.coords.length; i++) d.push(d[i - 1] + haversineKm(r.coords[i - 1], r.coords[i]));
      r.cum = d;
      r.casing = L.polyline(r.coords, { color: "#fff", weight: 9, opacity: 0.95, interactive: false });
      r.line = L.polyline(r.coords, { color: r.color, weight: 4, opacity: 0.6 });
      r.line.on("click", function (e) {
        L.DomEvent.stopPropagation(e);
        if (selected === r.id) openSV(e.latlng); else select(r.id, { from: "map" });
      });
      // as text, not HTML: on a shared page the title comes from the link itself
      var tip = document.createElement("span");
      tip.textContent = r.title || "";
      r.line.bindTooltip(tip, { sticky: true, direction: "top", opacity: 0.9 });
    });

    var start = routes[0].coords[0];
    startPin(start).addTo(map).bindPopup("Start / finish");
    // your own plan's start becomes the form's default; a shared link's (maybe a
    // friend's home) doesn't
    if (own) {
      store(LAST_KEY, { lat: start[0], lng: start[1], label: plan.label || "" });
      // and onto the recent starts the search box offers first (however you entered
      // it: picked, typed + Enter or a pin; bare lat,lng pins aren't worth listing)
      var label = plan.label || "";
      if (label && !/^\s*[-+]?\d{1,3}(\.\d+)?\s*,\s*[-+]?\d{1,3}(\.\d+)?\s*$/.test(label)) {   // a bare lat,lng pin
        var rec = load("windroute:recent-starts");
        rec = (Array.isArray(rec) ? rec : []).filter(function (r) {
          return r && r.label !== label &&
            !(Math.abs(r.lat - start[0]) < 0.0015 && Math.abs(r.lng - start[1]) < 0.002);
        });
        rec.unshift({ label: label, lat: start[0], lng: start[1] });
        store("windroute:recent-starts", rec.slice(0, 5));
      }
    }

    function openSV(latlng) {
      L.popup().setLatLng(latlng).setContent(svPopupHtml(latlng.lat, latlng.lng)).openOn(map);
    }
    map.on("click", function (e) { openSV(e.latlng); });

    function styleAll() {
      routes.forEach(function (r) {
        var isSel = r.id === selected;
        var visible = isSel || r.pick || showAll || r.id === hot;
        if (!visible) {
          map.removeLayer(r.line); map.removeLayer(r.casing);
          return;
        }
        if (isSel) {
          r.casing.addTo(map);
          r.line.setStyle({ weight: 5.5, opacity: 1 }).addTo(map);
        } else {
          map.removeLayer(r.casing);
          if (r.id === hot) r.line.setStyle({ weight: 5, opacity: 1 }).addTo(map).bringToFront();
          else r.line.setStyle({ weight: r.pick ? 3.5 : 2.5, opacity: r.pick ? 0.55 : 0.4 }).addTo(map);
        }
      });
      var sel = routes[selected];
      if (sel) { sel.casing.bringToFront(); sel.line.bringToFront(); }
    }

    function drawArrows(r) {
      arrows.clearLayers();
      var total = r.cum[r.cum.length - 1];
      if (!total) return;
      var n = Math.max(6, Math.min(16, Math.round(total / 4)));
      var j = 1;
      for (var k = 1; k < n; k++) {
        var target = (total * k) / n;
        while (j < r.cum.length - 1 && r.cum[j] < target) j++;
        var a = r.coords[j - 1], b = r.coords[j];
        var deg = bearing(a, b);
        L.marker(b, { interactive: false, keyboard: false, icon: L.divIcon({
          // a small white chevron sitting on the line, pointing the way you ride
          className: "dir-arrow", iconSize: [14, 14], iconAnchor: [7, 7],
          html: '<svg viewBox="0 0 14 14" style="transform:rotate(' + deg.toFixed(0) + 'deg)">' +
            '<path d="M3.5 9 7 5.5 10.5 9" fill="none" stroke="' + r.color + '" stroke-width="4" stroke-linecap="round" stroke-linejoin="round"/>' +
            '<path d="M3.5 9 7 5.5 10.5 9" fill="none" stroke="#fff" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>' }) })
          .addTo(arrows);
      }
    }

    // ---- wind along the route ----
    function clock(h) {
      if (!t0 || isNaN(t0)) return "+" + h.toFixed(1) + " h";
      var d = new Date(t0.getTime() + h * 3600e3), hh = d.getHours(), mm = d.getMinutes();
      return (hh % 12 || 12) + ":" + (mm < 10 ? "0" : "") + mm + " " + (hh < 12 ? "AM" : "PM");
    }
    function windFor(r) {                         // ride it once, cache on the route
      if (!r.wind) r.wind = Wr.rideWind(r.coords, field, plan.pace_mph);
      return r.wind.seg;
    }
    // Distance-weighted wind over segments [i0, i1): mean vector, headwind, time.
    function sectionWind(r, i0, i1) {
      var seg = windFor(r), u = 0, v = 0, hw = 0, w = 0;
      for (var i = i0; i < i1; i++) {
        var d = r.cum[i + 1] - r.cum[i];
        u += seg[i].u * d; v += seg[i].v * d; hw += seg[i].hw * d; w += d;
      }
      if (!w) return null;
      u /= w; v /= w; hw /= w;
      var mph = Math.hypot(u, v);
      return { u: u, v: v, hw: hw, mph: mph, eff: Wr.effect(hw, mph),
               t: seg[Math.min(seg.length - 1, (i0 + i1) >> 1)].t };
    }
    function drawWind(r) {
      windMarks.clearLayers();
      if (!hasWind || !windOn) return;
      var total = r.cum[r.cum.length - 1];
      if (!total) return;
      var n = Math.max(6, Math.min(18, Math.round(total / 3.2)));   // ~2 mi sections
      var i0 = 0;
      for (var k = 0; k < n; k++) {
        var end = total * (k + 1) / n, i1 = i0;
        while (i1 < r.cum.length - 1 && r.cum[i1 + 1] <= end) i1++;
        if (i1 <= i0) continue;
        var sw = sectionWind(r, i0, i1);
        var midKm = (r.cum[i0] + r.cum[i1]) / 2, m = i0;
        while (m < i1 && r.cum[m] < midKm) m++;
        if (sw) {
          var from = Wr.fromDeg(sw.u, sw.v), col = Wr.COLORS[sw.eff];
          var dist = unitMi ? midKm * 0.621371 : midKm;
          var tip = "<b>" + (unitMi ? "Mile " : "Km ") + dist.toFixed(1) + " · ~" + clock(sw.t) + "</b><br>" +
            Math.round(sw.mph) + " mph from " + Wr.compass(from) + "<br>" +
            (sw.eff === "calm" ? "about calm" : sw.eff === "cross"
              ? Math.round(Math.abs(sw.hw)) + " mph along you · mostly crosswind"
              : Math.round(Math.abs(sw.hw)) + " mph " + Wr.LABELS[sw.eff]);
          L.marker(r.coords[m], { keyboard: false, zIndexOffset: 500, icon: L.divIcon({
            // a slim flat wind arrow (points where the wind blows), colored by how
            // it hits you, with a thin white halo so it reads on any basemap
            className: "wind-mark", iconSize: [28, 28], iconAnchor: [14, 14],
            html: '<svg viewBox="0 0 24 24" aria-hidden="true"><g transform="rotate(' + ((from + 180) % 360).toFixed(0) + ' 12 12)">' +
              '<path d="M12 2.5 17 11 13.3 9.6V21.5h-2.6V9.6L7 11Z" fill="' + col + '" stroke="#fff" stroke-width="1.4" stroke-linejoin="round" paint-order="stroke"/>' +
              '</g></svg>' }) })
            .bindTooltip(tip, { direction: "top", offset: [0, -10], opacity: 0.95 })
            .addTo(windMarks);
        }
        i0 = i1;
      }
    }
    // smoothed per-segment wind effect for the strip under the profile
    function windStrip(r, X, y, h) {
      if (!hasWind || !windOn) return "";
      var seg = windFor(r), cum = r.cum, n = seg.length, win = 0.25;   // ±0.25 km
      var pre = [0], preM = [0];
      for (var i = 0; i < n; i++) {
        var d = cum[i + 1] - cum[i];
        pre.push(pre[i] + seg[i].hw * d); preM.push(preM[i] + seg[i].mph * d);
      }
      var out = "", runEff = null, runX = 0, a = 0, b = 0;
      for (i = 0; i <= n; i++) {
        var eff = null;
        if (i < n) {
          var c = (cum[i] + cum[i + 1]) / 2;
          while (a < n && cum[a + 1] < c - win) a++;
          while (b < n && cum[b] < c + win) b++;
          var span = cum[b] - cum[a] || 1;
          eff = Wr.effect((pre[b] - pre[a]) / span, (preM[b] - preM[a]) / span);
        }
        if (eff !== runEff) {
          if (runEff) out += '<rect x="' + runX.toFixed(1) + '" y="' + y + '" width="' + Math.max(0.5, X(cum[i]) - runX).toFixed(1) +
            '" height="' + h + '" fill="' + Wr.COLORS[runEff] + '"/>';
          runEff = eff; runX = X(cum[i]);
        }
      }
      return out;
    }
    document.querySelectorAll("[data-wind-toggle]").forEach(function (btn) {
      if (!hasWind) { btn.hidden = true; return; }
      btn.addEventListener("click", function () {
        windOn = !windOn;
        btn.setAttribute("aria-pressed", windOn ? "true" : "false");
        var r = routes[selected];
        if (r) { drawWind(r); renderProfile(r); }
      });
    });
    var legendWind = document.getElementById("legend-wind");
    if (legendWind) legendWind.hidden = !hasWind;

    // Is the map still where fitTo put it? Once the rider pans or zooms it's theirs,
    // and a window resize leaves it alone.
    var framed = false;
    function theirs() { framed = false; }
    map.on("dragstart", theirs);
    mapEl.addEventListener("wheel", theirs, { passive: true });
    mapEl.addEventListener("dblclick", theirs);
    mapEl.addEventListener("click", function (e) { if (e.target.closest(".leaflet-control-zoom")) theirs(); }, true);

    function fitTo(r, instant) {
      var bounds = r.line.getBounds();
      framed = true;
      // wide screens: clear of the controls on top and whatever card is at the bottom
      var low = cmpOpen() ? cmpSheet : document.getElementById("elev-card");
      // phones: the profile card only covers the map in full-screen mode
      var pad = !mobile.matches ? { tl: [50, 76], br: [50, (low ? low.offsetHeight : 160) + 30] }
        : document.body.classList.contains("map-full") ? { tl: [30, 74], br: [30, 210] } : { tl: [20, 74], br: [20, 34] };
      var opts = { paddingTopLeft: pad.tl, paddingBottomRight: pad.br, duration: 0.6, maxZoom: 15 };
      if (instant) { opts.animate = false; map.fitBounds(bounds, opts); } else map.flyToBounds(bounds, opts);
    }

    var cards = Array.prototype.slice.call(document.querySelectorAll(".rcard[data-route]"));
    var rows = Array.prototype.slice.call(document.querySelectorAll("tr[data-route]"));

    function select(id, opts) {
      opts = opts || {};
      var r = routes[id];
      if (!r) return;
      selected = id;
      window.wrState = { payload: payload, selected: id };     // read by the Share button
      styleAll();
      drawArrows(r);
      drawWind(r);
      cards.forEach(function (c) {
        var on = +c.getAttribute("data-route") === id;
        c.classList.toggle("active", on);
        if (!on) c.classList.remove("open");
      });
      rows.forEach(function (c) { c.classList.toggle("active", +c.getAttribute("data-route") === id); });
      var card = cards.filter(function (c) { return +c.getAttribute("data-route") === id; })[0];
      if (opts.from !== "pager") syncPager(opts.instant);
      if (card && !mobile.matches) {
        if (!opts.instant || card !== cards[0]) revealCard(card);   // a shared link can open on a lower one
      } else if (card && opts.from !== "carousel") {
        card.scrollIntoView({ block: "nearest", inline: "center", behavior: opts.instant ? "auto" : "smooth" });
      }
      renderProfile(r);
      if (!opts.noFit) fitTo(r);                 // last: it leaves room for the profile card
    }

    // wide screens: bring the whole picked card into view. It grows its details open
    // while the last one shrinks, and the browser's own smooth scroll often gives up
    // when the layout moves under it, so follow the card until it has settled.
    var panelBody = document.getElementById("panel-body"), revealF = 0;
    function stopReveal() { cancelAnimationFrame(revealF); }
    ["wheel", "pointerdown"].forEach(function (ev) { panelBody.addEventListener(ev, stopReveal, { passive: true }); });
    function revealCard(card) {
      stopReveal();
      var t0 = performance.now(), last = t0;
      (function follow() {
        revealF = requestAnimationFrame(function (now) {
          var box = panelBody.getBoundingClientRect(), c = card.getBoundingClientRect();
          var over = c.top - (box.top + 76), under = c.bottom - (box.bottom - 12);   // 76: the header
          var by = over < 0 ? over : under > 0 ? Math.min(under, over) : 0;
          var done = now - t0 > 700;
          if (!done && !reduced.matches) by *= 1 - Math.exp(-Math.max(0, now - last) / 90);
          last = now;
          by = by < 0 ? Math.floor(by) : Math.ceil(by);
          if (by) panelBody.scrollTo({ top: panelBody.scrollTop + by, behavior: "instant" });
          if (!done) follow();
        });
      })();
    }

    // pointing at a card or a table row shows its route on the map, and the other way round
    var hot = -1, canHover = window.matchMedia("(hover: hover)");
    function setHot(id) {
      if (id === hot) return;
      hot = id;
      styleAll();
    }
    cards.concat(rows).forEach(function (el) {
      var id = +el.getAttribute("data-route");
      el.addEventListener("mouseenter", function () { if (canHover.matches && !mobile.matches) setHot(id); });
      el.addEventListener("mouseleave", function () { if (hot === id) setHot(-1); });
    });
    routes.forEach(function (r) {
      function mark(on) {
        cards.forEach(function (c) { c.classList.toggle("hot", on && +c.getAttribute("data-route") === r.id); });
      }
      r.line.on("mouseover", function () { mark(true); });
      r.line.on("mouseout", function () { mark(false); });
    });

    // ---- compare table: sortable, and on wide screens it opens over the map ----
    var cmpBtn = document.getElementById("cmp-btn"), cmpSheet = document.getElementById("cmp-sheet");
    var cmpTable = document.querySelector("table.cmp");
    var cmpWrap = cmpTable && cmpTable.closest(".tablewrap"), cmpHome = cmpWrap && cmpWrap.parentNode;
    function cmpOpen() { return !!cmpSheet && !cmpSheet.hidden; }
    function showCmp(on, quiet) {
      if (!cmpSheet || !cmpWrap || on === cmpOpen()) return;
      (on ? cmpSheet : cmpHome).appendChild(cmpWrap);
      cmpSheet.hidden = !on;
      document.body.classList.toggle("cmp-open", on);
      cmpBtn.setAttribute("aria-expanded", on ? "true" : "false");
      if (quiet) return;
      if (!on && routes[selected]) renderProfile(routes[selected]);   // its card was hidden
      if (routes[selected]) fitTo(routes[selected]);
      (on ? document.getElementById("cmp-close") : cmpBtn).focus({ preventScroll: true });
    }
    if (cmpBtn && cmpSheet) {
      cmpBtn.addEventListener("click", function () { showCmp(!cmpOpen()); });
      document.getElementById("cmp-close").addEventListener("click", function () { showCmp(false); });
      document.addEventListener("keydown", function (e) { if (e.key === "Escape" && cmpOpen()) showCmp(false); });
    }
    // "1:33" -> 93, "150 ft" -> 150, "+0.42" -> 0.42; a missing value is NaN
    function cellValue(text) {
      var t = /^(\d+):(\d\d)$/.exec(text);
      return t ? +t[1] * 60 + +t[2] : parseFloat(text);
    }
    if (cmpTable) {
      var heads = Array.prototype.slice.call(cmpTable.querySelectorAll("th"));
      heads.forEach(function (th, i) {
        th.querySelector("button").addEventListener("click", function () {
          var name = th.textContent.trim(), was = th.getAttribute("aria-sort");
          // scores read best first; everything else starts low to high
          var up = was ? was !== "ascending" : !(name === "Wind" || name === "Score");
          heads.forEach(function (h) { h.removeAttribute("aria-sort"); });
          th.setAttribute("aria-sort", up ? "ascending" : "descending");
          rows.sort(function (a, b) {
            var x = a.cells[i].textContent.trim(), y = b.cells[i].textContent.trim();
            if (name === "Route") return up ? x.localeCompare(y) : y.localeCompare(x);
            x = cellValue(x); y = cellValue(y);
            if (isNaN(x) || isNaN(y)) return isNaN(x) - isNaN(y);      // blanks last either way
            return up ? x - y : y - x;
          });
          rows.forEach(function (row) { row.parentNode.appendChild(row); });
        });
      });
    }

    // phones: a tap on the selected card opens / closes its details. Opening pulls the
    // sheet up and, once the card has grown, brings its end on screen.
    function toggleCard(c, r) {
      var on = c.classList.toggle("open");
      renderProfile(r);
      if (!on) return;
      if (c.closest(".sec-picks") && window.wrSheet) window.wrSheet.full();
      setTimeout(function () {
        if (!c.classList.contains("open")) return;
        var under = c.getBoundingClientRect().bottom + 12 - window.innerHeight;
        if (under > 0) window.scrollBy({ top: under, behavior: reduced.matches ? "auto" : "smooth" });
      }, 650);
    }

    cards.forEach(function (c) {
      var id = +c.getAttribute("data-route");
      c.addEventListener("click", function (e) {
        if (e.target.closest("a, button, .mini")) return;      // GPX link, send button, chart
        if (mobile.matches && id === selected) { toggleCard(c, routes[id]); return; }
        select(id, { from: "card" });
      });
      c.addEventListener("keydown", function (e) {
        if (e.target.closest("a, button")) return;
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          if (mobile.matches && id === selected) toggleCard(c, routes[id]); else select(id, { from: "card" });
        }
      });
    });
    rows.forEach(function (row) {
      row.addEventListener("click", function () { select(+row.getAttribute("data-route"), { from: "table" }); });
    });
    document.addEventListener("keydown", function (e) {
      if (/^(INPUT|SELECT|TEXTAREA)$/.test((e.target.tagName || ""))) return;
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        var list = cmpOpen() ? rows : cards;          // the order on screen
        var order = list.map(function (c) { return +c.getAttribute("data-route"); });
        var at = order.indexOf(selected);
        var next = order[(at + (e.key === "ArrowDown" ? 1 : order.length - 1)) % order.length];
        select(next, { from: "key" });
        var item = list[order.indexOf(next)];
        if (cmpOpen()) item.scrollIntoView({ block: "nearest" }); else item.focus({ preventScroll: true });
      }
    });

    document.querySelectorAll('input[name="layers"]').forEach(function (inp) {
      inp.addEventListener("change", function () { showAll = inp.value === "all" && inp.checked; styleAll(); syncPager(true); });
    });

    // phones, full-screen map: the bottom card pages through the routes on the map.
    // It's a native snap scroller, so a swipe tracks the finger and keeps its momentum.
    var track = document.getElementById("pg-track");
    var prev = document.getElementById("pg-prev"), next = document.getElementById("pg-next");
    var pageIds = [], pageT = null;
    function pageAt() { return track.clientWidth ? Math.round(track.scrollLeft / track.clientWidth) : 0; }
    function syncPager(instant) {
      if (!track) return;
      var ids = routes.filter(function (r) { return r.pick || showAll || r.id === selected; })
        .map(function (r) { return r.id; });
      if (ids.join() !== pageIds.join()) {
        pageIds = ids;
        track.textContent = "";
        ids.forEach(function (id) {               // as text: shared titles come from the link
          var page = document.createElement("div"), b = document.createElement("b"), s = document.createElement("span");
          page.className = "page";
          page.style.setProperty("--c", routes[id].color);
          b.textContent = routes[id].title || "Route";
          s.textContent = routes[id].meta || "";
          page.appendChild(b); page.appendChild(s);
          track.appendChild(page);
        });
      }
      var at = pageIds.indexOf(selected);
      track.scrollTo({ left: at * track.clientWidth, behavior: instant || reduced.matches ? "auto" : "smooth" });
      ends(at);
    }
    function ends(at) { prev.disabled = at <= 0; next.disabled = at >= pageIds.length - 1; }
    function step(by) {
      var id = pageIds[pageIds.indexOf(selected) + by];
      if (id !== undefined) select(id, { from: "arrows" });
    }
    if (track) {
      track.addEventListener("scroll", function () {
        clearTimeout(pageT);
        pageT = setTimeout(function () {
          if (!document.body.classList.contains("map-full")) return;
          var id = pageIds[pageAt()];
          if (id !== undefined && id !== selected) { select(id, { from: "pager" }); ends(pageAt()); }
        }, 90);
      }, { passive: true });
      prev.addEventListener("click", function () { step(-1); });
      next.addEventListener("click", function () { step(1); });
    }

    // phones: the card lists are swipeable carousels — the card you settle on is selected
    if ("IntersectionObserver" in window) {
      document.querySelectorAll(".routes.carousel").forEach(function (track) {
        // only once the rider swipes this row: on load every row reports its first
        // card in view, and the "more candidates" row would steal the top pick
        var swiped = false;
        track.addEventListener("scroll", function () { swiped = true; }, { passive: true });
        var io = new IntersectionObserver(function (entries) {
          if (!mobile.matches || !swiped) return;
          entries.forEach(function (en) {
            if (en.isIntersecting && en.intersectionRatio > 0.75) {
              var id = +en.target.getAttribute("data-route");
              if (id !== selected) select(id, { from: "carousel" });
            }
          });
        }, { root: track, threshold: [0.75] });
        track.querySelectorAll(".rcard").forEach(function (c) { io.observe(c); });
      });
    }

    // ---- elevation profile (inline SVG) with hover-tracking on the map ----
    var elevEl = document.getElementById("elev");
    var nameEl = document.getElementById("elev-name");
    var metaEl = document.getElementById("elev-meta");
    var dotEl = document.getElementById("elev-dot");

    function smooth(vals, win) {
      if (win < 2) return vals.slice();
      var out = [], half = Math.floor(win / 2);
      for (var i = 0; i < vals.length; i++) {
        var lo = Math.max(0, i - half), hi = Math.min(vals.length - 1, i + half), s = 0;
        for (var j = lo; j <= hi; j++) s += vals[j];
        out.push(s / (hi - lo + 1));
      }
      return out;
    }

    function renderProfile(r) {
      if (nameEl) nameEl.textContent = r.title;
      if (metaEl) metaEl.textContent = r.meta || "";
      if (dotEl) dotEl.style.setProperty("--c", r.color);
      drawProfile(elevEl, r);
      // phones: the opened card carries its own copy, with a key to the colors
      cards.forEach(function (c) {
        var mini = c.querySelector(".mini");
        if (!mobile.matches || !c.classList.contains("open") || +c.getAttribute("data-route") !== r.id) {
          if (mini) mini.remove();
          return;
        }
        if (!mini) {
          mini = document.createElement("div");
          mini.className = "mini";
          mini.innerHTML = '<div class="elev"></div><div class="key">Wind you\u2019ll meet: ' +
            '<span><i style="background:var(--wind-head, #dc2626)"></i>head</span>' +
            '<span><i style="background:var(--wind-cross, #d97706)"></i>cross</span>' +
            '<span><i style="background:var(--wind-tail, #16a34a)"></i>tail</span></div>';
          c.querySelector(".acts").after(mini);
        }
        mini.querySelector(".key").hidden = !(hasWind && windOn);
        drawProfile(mini.querySelector(".elev"), r);
      });
    }

    function drawProfile(elevEl, r) {
      if (!elevEl) return;
      elevEl.innerHTML = "";
      var perM = unitMi ? 3.28084 : 1, eUnit = unitMi ? " ft" : " m";   // heights in the plan's unit
      var eles = r.eles || [];
      if (eles.length < 3 || eles.length !== r.coords.length) {
        elevEl.innerHTML = '<div class="elev-empty">No elevation data for this route.</div>';
        return;
      }
      var H = mobile.matches ? 64 : 96;
      var W = Math.max(260, Math.round(elevEl.clientWidth || 600));
      var padL = 40, padR = 8, padT = 6, padB = hasWind && windOn ? 24 : 16;
      var total = r.cum[r.cum.length - 1] || 1;
      var ev = smooth(eles, Math.max(3, Math.round(eles.length / 90)));
      var lo = Math.min.apply(null, ev), hi = Math.max.apply(null, ev);
      var span = Math.max(10, hi - lo);
      lo -= span * 0.08; span *= 1.16;
      var X = function (km) { return padL + (km / total) * (W - padL - padR); };
      var Y = function (v) { return padT + (1 - (v - lo) / span) * (H - padT - padB); };
      var d = "M" + X(0).toFixed(1) + "," + Y(ev[0]).toFixed(1);
      for (var i = 1; i < ev.length; i++) d += "L" + X(r.cum[i]).toFixed(1) + "," + Y(ev[i]).toFixed(1);
      var base = H - padB;
      var area = d + "L" + X(total).toFixed(1) + "," + base + "L" + X(0).toFixed(1) + "," + base + "Z";
      var unitLen = unitMi ? total * 0.621371 : total;
      var gid = "eg" + r.id + "-" + (elevEl.id || "card");
      var svg =
        '<svg viewBox="0 0 ' + W + " " + H + '" width="' + W + '" height="' + H + '" role="img" aria-label="Elevation profile">' +
        '<defs><linearGradient id="' + gid + '" x1="0" y1="0" x2="0" y2="1">' +
        '<stop offset="0" stop-color="' + r.color + '" stop-opacity=".35"/><stop offset="1" stop-color="' + r.color + '" stop-opacity=".03"/></linearGradient></defs>' +
        '<path d="' + area + '" fill="url(#' + gid + ')"/>' +
        '<path d="' + d + '" fill="none" stroke="' + r.color + '" stroke-width="2" stroke-linejoin="round"/>' +
        '<line x1="' + padL + '" y1="' + base + '" x2="' + (W - padR) + '" y2="' + base + '" style="stroke:var(--line-2)"/>' +
        windStrip(r, X, base + 2, 5) +
        '<text x="' + (padL - 5) + '" y="' + (Y(hi) + 4).toFixed(1) + '" font-size="10" text-anchor="end" style="fill:var(--faint)">' + Math.round(hi * perM) + '</text>' +
        '<text x="' + (padL - 5) + '" y="' + (base).toFixed(1) + '" font-size="10" text-anchor="end" style="fill:var(--faint)">' + Math.round(Math.min.apply(null, ev) * perM) + eUnit + '</text>' +
        '<text x="' + padL + '" y="' + (H - 3) + '" font-size="10" style="fill:var(--faint)">0</text>' +
        '<text x="' + (W - padR) + '" y="' + (H - 3) + '" font-size="10" text-anchor="end" style="fill:var(--faint)">' + unitLen.toFixed(1) + (unitMi ? " mi" : " km") + '</text>' +
        '<g class="elev-hover" style="display:none"><line y1="' + padT + '" y2="' + base + '" style="stroke:var(--dim)" stroke-dasharray="3 3"/>' +
        '<circle r="4" fill="#fff" stroke="' + r.color + '" stroke-width="2.5"/>' +
        '<text font-size="11" font-weight="700" style="fill:var(--ink)"></text></g>' +
        '<rect x="' + padL + '" y="0" width="' + (W - padL - padR) + '" height="' + H + '" fill="transparent" style="cursor:crosshair"/>' +
        "</svg>";
      elevEl.innerHTML = svg;

      var svgEl = elevEl.querySelector("svg");
      var g = svgEl.querySelector(".elev-hover");
      var hl = g.querySelector("line"), hc = g.querySelector("circle"), ht = g.querySelector("text");
      function at(clientX) {
        var box = svgEl.getBoundingClientRect();
        var x = ((clientX - box.left) / box.width) * W;
        var km = Math.max(0, Math.min(total, ((x - padL) / (W - padL - padR)) * total));
        var lo2 = 0, hi2 = r.cum.length - 1;               // nearest point by distance
        while (hi2 - lo2 > 1) { var mid = (lo2 + hi2) >> 1; if (r.cum[mid] < km) lo2 = mid; else hi2 = mid; }
        var k = (km - r.cum[lo2] < r.cum[hi2] - km) ? lo2 : hi2;
        var px = X(r.cum[k]), py = Y(ev[k]);
        g.style.display = "";
        hl.setAttribute("x1", px); hl.setAttribute("x2", px);
        hc.setAttribute("cx", px); hc.setAttribute("cy", py);
        var dist = unitMi ? r.cum[k] * 0.621371 : r.cum[k];
        var txt = Math.round(eles[k] * perM) + eUnit + " · " + dist.toFixed(1) + (unitMi ? " mi" : " km");
        if (hasWind && windOn) {
          var sw = sectionWind(r, Math.max(0, k - 3), Math.min(r.coords.length - 1, k + 3));
          if (sw) txt += " · ~" + clock(sw.t) + " · " + (sw.eff === "calm" ? "calm" :
            Math.round(sw.eff === "cross" ? sw.mph : Math.abs(sw.hw)) + " mph " + Wr.LABELS[sw.eff]);
        }
        ht.textContent = txt;
        var right = px > W * 0.7;
        ht.setAttribute("x", right ? px - 8 : px + 8);
        ht.setAttribute("text-anchor", right ? "end" : "start");
        ht.setAttribute("y", Math.max(padT + 10, py - 8));
        var ll = r.coords[k];
        if (!hoverPin) {
          hoverPin = L.marker(ll, { interactive: false, keyboard: false, zIndexOffset: 2000,
            icon: L.divIcon({ className: "", html: '<div class="hover-pin"></div>', iconSize: [14, 14], iconAnchor: [7, 7] }) });
        }
        hoverPin.setLatLng(ll).addTo(map);
        var pin = hoverPin.getElement && hoverPin.getElement();
        if (pin && pin.firstChild) pin.firstChild.style.setProperty("--c", r.color);
      }
      function out() {
        g.style.display = "none";
        if (hoverPin) map.removeLayer(hoverPin);
      }
      svgEl.addEventListener("mousemove", function (e) { at(e.clientX); });
      svgEl.addEventListener("mouseleave", out);
      svgEl.addEventListener("touchstart", function (e) { if (e.touches[0]) at(e.touches[0].clientX); }, { passive: true });
      svgEl.addEventListener("touchmove", function (e) { if (e.touches[0]) at(e.touches[0].clientX); }, { passive: true });
      svgEl.addEventListener("touchend", out);
      svgEl.addEventListener("touchcancel", out);
    }

    // full-screen map on / off: frame the route in the new map size
    document.addEventListener("wr:mapfull", function () {
      if (!routes[selected]) return;
      fitTo(routes[selected]);
      syncPager(true);
      // back in the sheet: the route you paged to is the card in view
      if (!document.body.classList.contains("map-full")) {
        var card = cards.filter(function (c) { return +c.getAttribute("data-route") === selected; })[0];
        var row = card && card.closest(".carousel");
        if (row) row.scrollLeft = card.offsetLeft - (row.clientWidth - card.offsetWidth) / 2;
      }
    });

    var resizeT = null;
    window.addEventListener("resize", function () {
      clearTimeout(resizeT);
      // only re-measure on a width change: iOS fires resize as its toolbar hides on
      // scroll, and an opened card would then shrink the map
      resizeT = setTimeout(function () {
        var wider = window.innerWidth !== lastW;
        if (wider) { lastW = window.innerWidth; sizeStage(); }
        if (mobile.matches) showCmp(false, true);              // the table lives in the sheet there
        map.invalidateSize();
        if (!routes[selected]) return;
        renderProfile(routes[selected]);
        if (framed && (wider || !mobile.matches)) fitTo(routes[selected], true);
      }, 150);
    });

    // initial view: everything, then settle on the chosen route
    var all = L.featureGroup(routes.filter(function (r) { return r.pick; }).map(function (r) { return r.line; }));
    map.fitBounds(all.getBounds(), { padding: [40, 40] });
    select(routes[firstId] ? firstId : 0, { instant: true });
    // the selected card's "Details" line and late web fonts change the cards'
    // height: measure again once they settle, then re-frame the route
    function settle() {
      var before = getComputedStyle(document.documentElement).getPropertyValue("--sheet-peek");
      sizeStage();
      if (getComputedStyle(document.documentElement).getPropertyValue("--sheet-peek") === before) return;
      map.invalidateSize();
      if (routes[selected]) fitTo(routes[selected]);
    }
    requestAnimationFrame(settle);
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(settle);
  }
})();
