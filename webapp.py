"""Local web front-end for windroute — run it, open a browser, plan a ride.

A thin Flask layer over `windroute.planner` + `windroute.render` (the same pipeline
the CLI uses). Run it and a browser opens to a form; submit and you get the
recommended route plus two alternatives, each with its map and a GPX download.

    pip install -r requirements.txt
    python webapp.py            # or double-click run.bat

Run directly it binds to 127.0.0.1 (this machine only) unless HOST says otherwise;
a host runs it with waitress instead (see Procfile). Reads the OpenRouteService key
from ORS_API_KEY, exactly like the CLI.
"""
from __future__ import annotations

import base64
import datetime as dt
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import threading
import time
import uuid
import zlib
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import urlencode

from flask import Flask, jsonify, render_template, request, send_from_directory
from flask.logging import default_handler

from windroute import engine, render, planner, rwgps, cues, store
from windroute import workout as workoutmod
from windroute import club as clubmod

app = Flask(__name__)
# Flask's logger inherits WARNING from the root logger outside debug mode, which
# hid the per-plan "plan ok" line (ORS calls + stage timings). Show INFO and up.
app.logger.setLevel(logging.INFO)
# Same for the outside road lookups: how long each took, and why one failed.
_lookup_log = logging.getLogger("windroute.lookups")
_lookup_log.setLevel(logging.INFO)
if not _lookup_log.handlers:
    _lookup_log.addHandler(default_handler)
    _lookup_log.propagate = False
# Cache-buster for our own CSS/JS: changes on every (re)start, i.e. every deploy, so
# browsers never run a new page against a stale stylesheet or script.
app.jinja_env.globals["asset_v"] = str(int(time.time()))
# Reject oversized request bodies outright — the form is tiny.
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024

# Club mode: CLUB_CONFIG points at a club's club.json (e.g. club/club.json). The
# form then offers the club's start points instead of an address search, and plans
# prefer the club's roads out of town (windroute/club.py). Unset = the normal site.
# CLUB_HOSTS (comma list, e.g. "routes.illinicycling.org") makes ONE service serve
# both: requests to those host names get the club site, every other host the normal
# one. Without CLUB_HOSTS the whole service is the club site. Club plans use
# CLUB_ORS_API_KEY when it's set (the club's own routing quota), else ORS_API_KEY.
_club_cfg = os.environ.get("CLUB_CONFIG", "").strip()
CLUB = (clubmod.load(_club_cfg if os.path.isabs(_club_cfg)
                     else Path(__file__).parent / _club_cfg) if _club_cfg else None)
CLUB_HOSTS = {h.strip().lower() for h in os.environ.get("CLUB_HOSTS", "").split(",")
              if h.strip()}


# The main site's address, for the club page's "Full planner" button.
MAIN_SITE_URL = (os.environ.get("MAIN_SITE_URL") or os.environ.get("PUBLIC_URL")
                 or "https://bikeroutegen.onrender.com").rstrip("/") + "/"
OWN_START = clubmod.OWN_START   # club form: "Your address" instead of a club start


def current_club():
    """The club this request is for, or None for the normal site."""
    if CLUB is None:
        return None
    if not CLUB_HOSTS:
        return CLUB
    host = (request.host or "").split(":")[0].lower()
    return CLUB if host in CLUB_HOSTS else None


@app.context_processor
def _club_context():
    # ESRI_API_KEY, when set, also goes to the page: Esri keys are made for browser
    # use (restrict it to this site's referrer in the ArcGIS dashboard).
    return {"club": current_club(), "esri_key": os.environ.get("ESRI_API_KEY", ""),
            "main_site_url": MAIN_SITE_URL}


def _ors_key(club):
    return (club is not None and os.environ.get("CLUB_ORS_API_KEY")) or os.environ.get("ORS_API_KEY")

OUT_DIR = Path(__file__).parent / "static" / "out"
OUT_DIR.mkdir(parents=True, exist_ok=True)
MAX_AGE_S = 3600                      # delete generated maps/gpx older than this
_last_sweep = 0.0

# Each plan fans out to ~12-15 OpenRouteService calls, so a public instance needs a
# throttle to protect the shared free-tier quota from casual abuse. Simple in-memory
# sliding window per client IP (per worker process — good enough for a hobby host).
# SCALING CAVEAT: this state is per-process, so running multiple waitress threads/
# workers or multiple instances multiplies the effective limit by that count. If you
# ever raise the worker count, move this to a shared store (e.g. Redis) or the limit
# silently weakens. See docs/archive/CODE_HEALTH_WORKPLAN.md Task D3.
# Both limits can be changed with environment variables on the host.
RL_MAX = int(os.environ.get("RATE_LIMIT_PLANS", "30"))   # max plans ...
RL_WINDOW_S = 300                    # ... per IP per this many seconds
RL_MAX_SUGGEST = 300                 # address suggestions: one per pause in typing
_rl_lock = threading.Lock()
_rl_hits: dict[str, list[float]] = defaultdict(list)

# Site-wide cap on OpenRouteService calls over the last 24 h. The per-IP limit above
# can't stop several addresses together burning the whole free quota (2,000/day);
# this can. Leave some headroom for the owner's own CLI use of
# the same key. It's in memory, so it restarts when the host does; ORS's own quota
# message is the backstop after that.
SITE_ORS_PER_DAY = int(os.environ.get("SITE_ORS_PER_DAY", "1800"))
if CLUB is not None and CLUB_HOSTS and os.environ.get("CLUB_ORS_API_KEY"):
    SITE_ORS_PER_DAY *= 2                 # two sites on two keys, one shared counter
DAY_S = 24 * 3600
_ors_lock = threading.Lock()
_ors_marks: deque = deque([(time.time(), 0)])   # (time, process ORS total) per plan


def _site_quota_spent() -> bool:
    """Note a plan starting; True when the site has used its ORS budget for the day.

    Reads the process-wide call counter, so plans running at the same time are
    counted exactly. The mark kept from just before the 24 h window makes the count
    err on the high side, never the low one."""
    now, total = time.time(), engine.ors_call_total()
    with _ors_lock:
        while len(_ors_marks) > 1 and _ors_marks[1][0] <= now - DAY_S:
            _ors_marks.popleft()
        _ors_marks.append((now, total))
        return total - _ors_marks[0][1] >= SITE_ORS_PER_DAY


def _client_ip() -> str:
    """Who is asking, for the rate limits.

    On Render every request comes through Cloudflare, which sets CF-Connecting-IP itself
    and refuses a request that brings its own (checked Dec 2026). X-Forwarded-For starts
    with whatever the client sent, so it's never read here. Anywhere else both headers
    can be made up, so only the connection's own address counts. An IPv6 home has a whole
    /64 of addresses: they're one visitor."""
    ip = request.remote_addr or "?"
    if os.environ.get("RENDER"):              # set by the host
        ip = request.headers.get("CF-Connecting-IP", "").strip()
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:                        # missing or odd: all of those share one limit
        return "?"
    return str(ipaddress.ip_network((addr, 64), strict=False)) if addr.version == 6 else str(addr)


def _rate_limited(ip: str, most: int | None = None) -> bool:
    """Record a hit for ip; return True if it has exceeded the window allowance
    (`most`, default RL_MAX)."""
    now = time.time()
    with _rl_lock:
        recent = [t for t in _rl_hits[ip] if t > now - RL_WINDOW_S]
        if len(recent) >= (RL_MAX if most is None else most):
            _rl_hits[ip] = recent
            return True
        recent.append(now)
        _rl_hits[ip] = recent
        # Opportunistically drop IPs that have aged out so the map can't grow forever.
        if len(_rl_hits) > 2048:
            for k in [k for k, v in _rl_hits.items()
                      if not v or v[-1] < now - RL_WINDOW_S]:
                _rl_hits.pop(k, None)
        return False


def _clamp(value, lo: float, hi: float, default: float) -> float:
    """Parse value as a number and clamp it into [lo, hi]; default if unparseable.

    The HTML form's min/max are client-side only, so all numeric inputs are
    re-bounded here (a high `candidates`, especially, multiplies routing-API calls).
    """
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if v != v:                       # NaN
        return default
    return max(lo, min(hi, v))


@app.before_request
def _keep_store_alive():
    store.check_in()


@app.before_request
def _sweep_when_due():
    """Route files go after about an hour, as the privacy page says, even when nobody
    plans another ride (at most one look a minute; the uptime pinger is enough)."""
    global _last_sweep
    if time.time() - _last_sweep >= 60:
        _last_sweep = time.time()
        _sweep_old_files()


@app.after_request
def _security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    # Nobody may put these pages in a frame, except a club's own website (club.json
    # "embed_on") for the club site. X-Frame-Options can't name a site, so the club
    # site relies on the CSP frame-ancestors below instead.
    club = current_club()
    framers = " ".join(club.embed_on) if club is not None and club.embed_on else "'none'"
    if framers == "'none'":
        resp.headers["X-Frame-Options"] = "DENY"
    # OSM tile policy requires a Referer on browser tile requests; send only the
    # origin cross-site (no path/query, so route params never leak).
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "img-src 'self' data: https://tile.openstreetmap.org "
        "https://*.tile-cyclosm.openstreetmap.fr https://*.tile.opentopomap.org; "
        "style-src 'self' 'unsafe-inline'; "
        # address suggestions ask Esri (and, as a fallback, Photon, which refuses
        # requests from this server's host) straight from the browser
        "connect-src 'self' https://geocode.arcgis.com https://photon.komoot.io; "
        "script-src 'self'; base-uri 'none'; form-action 'self'; "
        f"frame-ancestors {framers}"
    )
    # Only assert HSTS when actually reached over HTTPS (Render terminates TLS and
    # forwards the original scheme), so a plain-HTTP local run isn't pinned to https.
    if request.headers.get("X-Forwarded-Proto", request.scheme) == "https":
        resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return resp

# Defaults shown in the form (match the CLI's).
FORM_DEFAULTS = {
    "location": "Chicago, IL", "distance": "30", "unit": "mi", "start": "now",
    "ride_type": "road", "speed": "17", "shapes": ["loop", "lollipop", "rectangle"],
    "surface_source": "ors", "ride_area": "", "tolerance": "3",
    "candidates": "10", "corrections": True, "classify": False, "refine": False,
    "club_start": "",
}
ALL_SHAPES = ["loop", "lollipop", "rectangle", "out-and-back"]
RIDE_TYPES = ("road", "gravel")
UNITS = ("mi", "km")
SURFACE_SOURCES = ("ors", "osm", "both")


def _choice(value, allowed, default):
    """`value` if it's one of `allowed`, else `default`. The form only offers these,
    but a hand-made request can send anything, and some of these values end up in
    file names and GPX/TCX text."""
    return value if value in allowed else default


def _form_shapes(f):
    return [s for s in f.getlist("shapes") if s in ALL_SHAPES] or FORM_DEFAULTS["shapes"]


def _sweep_old_files():
    """Drop maps/GPX from earlier sessions so static/out doesn't grow forever."""
    cutoff = time.time() - MAX_AGE_S
    for f in OUT_DIR.glob("*"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass
    for gpx in [g for g in _rwgps_sent if not (OUT_DIR / g).exists()]:
        _rwgps_sent.pop(gpx, None)            # its file is gone, so it can't be re-sent


# Hidden fields that carry an exact picked start point through an "Edit plan" trip.
PICKED_FIELDS = ("picked_lat", "picked_lng", "picked_label")
CHECKBOXES = ("classify", "refine")


def _form_values(f):
    """Form values from a submitted form or query string, over the defaults."""
    vals = {**FORM_DEFAULTS, **{k: f.get(k, "") for k in FORM_DEFAULTS
                                if k not in ("shapes",) + CHECKBOXES}}
    vals["shapes"] = _form_shapes(f)
    for k in CHECKBOXES:
        vals[k] = k in f
    for k in PICKED_FIELDS:
        vals[k] = f.get(k, "")
    return vals


@app.route("/")
def index():
    # "Edit plan" from a results page comes back here with the plan's inputs in
    # the query string (?edit=1&...), so the form opens as you left it.
    d = _form_values(request.args) if request.args.get("edit") else FORM_DEFAULTS
    return render_template("index.html", d=d, all_shapes=ALL_SHAPES, error=None)


@app.route("/healthz")
def healthz():
    """Cheap liveness check for an uptime pinger: no lookups, no templates."""
    return "ok", 200, {"Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store"}


@app.route("/about")
def about():
    return render_template("about.html")


@app.route("/suggest")
def suggest():
    """Type-ahead place suggestions for the location field (JSON). Same-origin
    proxy to the geocoder so the page's strict CSP can stay default-src 'self'."""
    if _rate_limited("suggest:" + _client_ip(), RL_MAX_SUGGEST):
        return jsonify([]), 429, {"Cache-Control": "no-store"}
    near = None
    try:                                       # bias toward the area on the map
        near = (float(request.args["lat"]), float(request.args["lng"]))
        if not (-90 <= near[0] <= 90 and -180 <= near[1] <= 180):
            near = None
    except (KeyError, ValueError):
        pass
    street = None                              # a street the browser found near the map
    if request.args.get("street"):
        street = {k: request.args.get(k, "") for k in ("street", "city", "state", "cc")}
    items = engine.suggest_places(request.args.get("q", "")[:80], count=6, near=near,
                                  street=street)
    resp = jsonify(items)
    # Retyping = instant. An empty answer isn't kept: it may be a passing outage, and
    # the browser would otherwise show "nothing found" for that text for 10 minutes.
    resp.headers["Cache-Control"] = "private, max-age=600" if items else "no-store"
    return resp


@app.route("/prefetch", methods=["POST"])
def prefetch():
    """Warm the road lookup (speed limits, route numbers, bike markings) for the
    area the plan form is showing, so a plan doesn't wait on OpenStreetMap. Fire
    and forget; the shared cache + in-flight joining keep repeats cheap."""
    data = request.get_json(silent=True) or {}
    try:
        lat, lng = float(data["lat"]), float(data["lng"])
        km = _clamp(data.get("km", 48), 1, 320, 48)
    except (KeyError, TypeError, ValueError):
        return jsonify({"ok": False}), 400
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return jsonify({"ok": False}), 400
    if _rate_limited("prefetch:" + _client_ip()):
        return jsonify({"ok": False}), 429
    planner.prefetch_area(lat, lng, km, exact=data.get("exact") is True)
    return jsonify({"ok": True}), 202


def _form_near(f):
    """(lat, lng) of the area on the form's map when Plan was pressed, or None."""
    try:
        lat, lng = float(f.get("near_lat", "")), float(f.get("near_lng", ""))
    except ValueError:
        return None
    return (lat, lng) if -90 <= lat <= 90 and -180 <= lng <= 180 else None


def _reshow(f, shapes, error, status):
    """Re-render the form with the submitted values and a message."""
    submitted = _form_values(f)
    submitted["shapes"] = shapes
    return render_template("index.html", d=submitted, all_shapes=ALL_SHAPES,
                           error=error), status


@app.route("/plan", methods=["POST"])
def plan():
    f = request.form
    shapes = _form_shapes(f)
    ride_type = _choice(f.get("ride_type"), RIDE_TYPES, "road")
    unit = _choice(f.get("unit"), UNITS, "mi")

    if _rate_limited(_client_ip()):
        return _reshow(f, shapes, "Too many plans in a short time — this is a small "
                       "shared instance. Please wait a few minutes and try again.", 429)
    if _site_quota_spent():
        return _reshow(f, shapes, "This site has used up today's share of its free "
                       "routing allowance. It frees up gradually over the next day; "
                       "please try again later.", 429)

    club = current_club()
    club_start = None
    if club is not None:                       # club mode: one of the club's starts,
        ids = [s["id"] for s in club.starts]   # or "Your address" (club roads in town)
        club_start = _choice(f.get("club_start"), ids + [OWN_START], ids[0])

    # If the user picked an autocomplete suggestion (and didn't then edit the text),
    # route from its exact coordinates but keep the readable label for display.
    location_arg = f.get("location", "").strip()
    label_override = None
    plat, plng = f.get("picked_lat", "").strip(), f.get("picked_lng", "").strip()
    plabel = f.get("picked_label", "").strip()
    if (plat and plng and plabel and plabel == location_arg
            and len(plabel) <= engine.MAX_PLACE_CHARS):
        try:
            location_arg = f"{float(plat)},{float(plng)}"
            label_override = plabel
        except ValueError:
            location_arg = f.get("location", "").strip()

    try:
        result = planner.plan_routes(
            location=location_arg,
            location_label=label_override,
            distance=_clamp(f.get("distance", 0), 1, 1000, 30),
            unit=unit,
            start=f.get("start", "now").strip() or "now",
            ride_type=ride_type,
            shapes=shapes,
            surface_source=_choice(f.get("surface_source"), SURFACE_SOURCES, "ors"),
            ride_area=(f.get("ride_area", "").strip() or None) if club is None else None,
            tolerance=_clamp(f.get("tolerance", 3), 0, 50, 3),
            speed=_clamp(f.get("speed", 17), 3, 40, 17),
            candidates=int(_clamp(f.get("candidates", 10), 1, 20, 10)),
            corrections=True,          # no-op on the site (notes live with the CLI)
            classify=("classify" in f),
            refine=("refine" in f),
            api_key=_ors_key(club),
            n_alternatives=2,
            near=_form_near(f),
            club=club, club_start=club_start,
        )
    except (ValueError, RuntimeError) as exc:      # expected: bad location, no key, no routes…
        # These carry user-friendly text from the planner; safe to show.
        return _reshow(f, shapes, str(exc)[:300], 400)
    except Exception:                              # unexpected: log it, stay generic
        app.logger.exception("plan_routes failed")
        return _reshow(f, shapes, "Something went wrong building that plan. Check your "
                       "inputs and try again; if it persists the routing or weather "
                       "service may be temporarily unavailable.", 500)

    # Observability (Task C2): per-plan ORS usage + process total, so a hosted
    # instance can see how fast it's burning the ~2000/day free-tier quota.
    # Stage timings show where a slow plan spent its time (mostly outside services).
    planner.finish_lookups(result)          # late road data: have it for the next plan here
    app.logger.info("plan ok: %d ORS calls (process total %d); %s",
                    result.ors_calls, engine.ors_call_total(), result.timing_line())

    view = build_results(result, unit=unit, ride_type=ride_type,
                         pace=_clamp(f.get("speed", 17), 3, 40, 17),
                         distance=_clamp(f.get("distance", 0), 1, 1000, 30), club=club)
    # "Edit plan" goes back to the form with exactly these inputs.
    edit_pairs = [("edit", "1")] + list(f.items(multi=True))
    return render_template(
        "results.html", label=result.location_label, when_str=view["when_str"],
        when_short=_when_short(result.when),
        meta=view["meta"], unit=unit, ride_type=ride_type, wind=view["wind"],
        timeline=view["timeline"], notes=view["notes"], warnings=view["warnings"],
        routes=view["routes"], payload=view["payload"],
        edit_url="/?" + urlencode(edit_pairs), rwgps=_rwgps_config())


SHARE_SIMPLIFY_M = 4          # keep in step with static/share.js SIMPLIFY_M / VERSION
SHARE_VERSION = 1


def _simplify_idx(coords, tol_m):
    """Douglas-Peucker on a local metre grid: indices kept (share.js simplifyIdx)."""
    n = len(coords)
    if n < 3:
        return list(range(n))
    kx = 111320 * math.cos(math.radians(coords[0][0]))
    ky = 110540
    xy = [(c[1] * kx, c[0] * ky) for c in coords]
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack, tol2 = [(0, n - 1)], tol_m * tol_m
    while stack:
        a, b = stack.pop()
        ax, ay = xy[a]
        dx, dy = xy[b][0] - ax, xy[b][1] - ay
        len2 = dx * dx + dy * dy
        best, bi = -1.0, -1
        for i in range(a + 1, b):
            px, py = xy[i][0] - ax, xy[i][1] - ay
            if len2 == 0:
                d2 = px * px + py * py
            else:
                t = max(0.0, min(1.0, (px * dx + py * dy) / len2))
                ex, ey = px - t * dx, py - t * dy
                d2 = ex * ex + ey * ey
            if d2 > best:
                best, bi = d2, i
        if best > tol2:
            keep[bi] = True
            stack += [(a, bi), (bi, b)]
    return [i for i in range(n) if keep[i]]


def _deltas(vals, scale):
    out, prev = [], 0
    for v in vals:
        q = int(math.floor(v * scale + 0.5))           # JS Math.round
        out.append(q - prev)
        prev = q
    return out


def share_fragment(payload, selected=0) -> str:
    """The `#fragment` of a /share link for a results payload (picks + `selected`),
    exactly as static/share.js `encode` builds it, so links made server-side (the
    MCP tools) open on the same page."""
    routes = [r for r in payload["routes"] if r["pick"] or r["id"] == selected]
    ids = [r["id"] for r in routes]
    packed_routes = []
    for r in routes:
        idx = _simplify_idx(r["coords"], SHARE_SIMPLIFY_M)
        lat = [r["coords"][i][0] for i in idx]
        lng = [r["coords"][i][1] for i in idx]
        ele = ([r["eles"][i] for i in idx]
               if r.get("eles") and len(r["eles"]) == len(r["coords"]) else [])
        packed_routes.append({"c": r["card"], "co": r["color"], "t": r["title"],
                              "m": r["meta"], "pk": 1 if r["pick"] else 0,
                              "la": _deltas(lat, 1e5), "ln": _deltas(lng, 1e5),
                              "el": _deltas(ele, 1)})
    packed = {"v": SHARE_VERSION, "u": payload["unit"], "rt": payload["ride_type"],
              "p": payload["plan"], "f": payload["field"],
              "s": ids.index(selected) if selected in ids else 0, "r": packed_routes}
    raw = json.dumps(packed, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    z = zlib.compressobj(9, zlib.DEFLATED, -15)        # deflate-raw, like the browser's
    data = z.compress(raw) + z.flush()
    return "z" + base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def workout_waypoints(fit, workout):
    """GPX waypoints for a workout's effort starts/ends ([] without one)."""
    return [(q["lat"], q["lng"], q["text"].split(":")[0], q["text"])
            for q in workoutmod.effort_course_points(fit, workout)]


def build_results(result, *, unit, ride_type, pace, distance, club=None, token=None):
    """Everything a results view needs from a `PlanResult`: one card per ranked route
    (options first), their GPX/TCX files in static/out (named `<token>-<i>`), and the
    page payload the map and share links read. Shared by the web page and the MCP
    tools so both describe a plan the same way."""
    _sweep_old_files()
    token = token or uuid.uuid4().hex[:8]
    per_unit = 1.0 if unit == "km" else 1.0 / 1.609344
    wind = result.wind
    when_str = f"{result.when:%a %b} {result.when.day}, {_clock(result.when)}"

    # Every ranked candidate gets a card, a map line and a GPX: the recommended +
    # alternatives first (each with its headline), then the rest in rank order.
    # Club mode keeps the list short: the picks + the next few best routes.
    option_of = {id(o.candidate): o for o in result.options}
    rest = [c for c in result.ranked if id(c) not in option_of]
    if club is not None:
        rest = rest[:CLUB_MORE_CANDIDATES]
    order = [o.candidate for o in result.options] + rest
    rank_of = {id(c): i + 1 for i, c in enumerate(result.ranked)}
    dlnames = render.dedupe_names([
        render.route_basename(result.when, c.distance_km, unit, c.shape,
                              wind.direction_from_deg) for c in order])
    routes, map_routes = [], []
    for i, c in enumerate(order):
        opt = option_of.get(id(c))
        role = opt.role if opt else "candidate"
        # The route's name is its title ("Philo–Tolono Loop"; a club route keeps its
        # own); the option's headline ("Quieter roads") becomes a small tag.
        headline = opt.headline if opt else c.shape.capitalize()
        name = c.name or c.label or headline
        colors = (club.route_colors if club is not None and club.route_colors
                  else ROUTE_COLORS)
        other = (club.candidate_color if club is not None and club.candidate_color
                 else CANDIDATE_COLOR)
        color = colors[i] if opt and i < len(colors) else other
        base = OUT_DIR / f"{token}-{i}"
        dist_num = f"{c.distance_km * per_unit:.1f}"
        title = f"{name} - {dist_num} {unit} {ride_type} {c.shape}"
        fit = c.workout_fit if result.workout is not None else None
        render.write_gpx(c.coords, str(base.with_suffix(".gpx")), name=title,
                         waypoints=workout_waypoints(fit, result.workout))
        # A TCX twin with turn cues (+ a workout's effort points): what "Send to
        # Ride with GPS" uploads.
        cue_list = workoutmod.merged_cues(c, fit, result.workout)
        if cue_list:
            base.with_suffix(".tcx").write_bytes(cues.tcx_bytes(
                c.coords, c.eles, cue_list, name=title,
                speed_kmh=pace if unit == "km" else pace * 1.609344))
        ride_time = engine.scoring._hhmm(c.ride_hours) if c.ride_hours else ""
        wind_line = engine.wind_summary(c) if wind.known else "no wind forecast"
        routes.append({
            "id": i, "role": role, "name": name, "headline": headline, "rank": rank_of.get(id(c), i + 1),
            "color": color, "shape": c.shape, "dist": f"{dist_num} {unit}",
            "dist_num": dist_num, "climb": _climb(c.ascent_m, unit), "ride_time": ride_time,
            "verdict": engine.wind_verdict(c), "wind_score": c.wind_score,
            "wind_line": wind_line, "reasons": _card_reasons(opt.reasons if opt else [], unit, wind_line,
                                                               c.traffic_frac * 100),
            "gravel_pct": c.unpaved_frac * 100,
            # busy highways + poor-for-bike arterials + fast roads: all "busy road"
            "hwy_pct": c.traffic_frac * 100,
            "path_pct": c.path_frac * 100,
            # painted lanes (any road, --surface-source osm) or the scored markings:
            # lanes on busy roads + sharrows (every plan)
            "lane_pct": max(c.bikelane_frac, c.busy_lane_frac + c.sharrow_frac) * 100,
            "turns": c.turns,
            "turns_per": c.turns / max(c.distance_km * per_unit, 0.1),
            "unrideable_pct": c.unrideable_frac * 100, "score": c.total_score,
            "club_pct": c.club_frac * 100 if club is not None else None,
            "gpx": f"{base.name}.gpx", "dlname": f"{dlnames[i]}.gpx",
            "rw_name": f"{name} · {result.when:%b} {result.when.day} · "
                       f"{dist_num} {unit} {c.shape}",
        })
        # Public once sent: never the start's name or address, nor the start time.
        routes[-1]["rw_desc"] = "\n".join(x for x in [
            f"Planned at {pace:g} {'km/h' if unit == 'km' else 'mph'}",
            f"Wind: {wind_line}",
            f"About {ride_time}, +{_climb(c.ascent_m, unit)} climbing" if ride_time else "",
            "Made with windroute",
        ] if x)
        meta = [f"{dist_num} {unit}", ride_time, f"+{_climb(c.ascent_m, unit)}", wind_line]
        card = routes[-1]
        map_routes.append({
            "id": i, "color": color, "pick": role != "candidate", "title": name,
            "meta": " · ".join(x for x in meta if x),
            "coords": [[round(lat, 5), round(lng, 5)] for lat, lng in c.coords],
            "eles": [round(e) for e in c.eles] if c.eles else [],
            # the card's own fields, so a shared link can redraw it with no server
            "card": {k: card[k] for k in SHARED_CARD_FIELDS},
        })

    dist = distance
    meta = (f"{dist:g} {unit} {ride_type} · "
            f"{pace:g} {'km/h' if unit == 'km' else 'mph'} pace")
    # an approximate start is a warning the rider must see, not a collapsed note
    warnings = [n for n in result.notes if n.startswith("start:")]
    notes = [n for n in result.notes if not n.startswith("start:")]
    if result.region is not None:              # terrain archetype as the first note
        notes = [result.region.note] + notes
    valid = _parse_iso(wind.valid_time)
    wind_ctx = {"from": engine.compass_label(wind.direction_from_deg),
                "deg": round(wind.direction_from_deg), "mph": round(wind.speed_mph, 1),
                "gust": round(wind.gust_mph, 1), "known": wind.known,
                "when": _clock(valid) if valid else wind.valid_time}
    timeline = _wind_timeline(result, order)
    # Everything the map (and a share link) needs, as one JSON blob in the page.
    payload = {
        "unit": unit, "ride_type": ride_type,
        "plan": {"label": result.location_label, "when": when_str, "meta": meta,
                 "start": result.when.isoformat(timespec="minutes"),
                 "pace_mph": round(pace if unit == "mi" else pace / 1.609344, 2),
                 "wind": wind_ctx, "timeline": timeline},
        "field": _field_json(wind),
        "routes": map_routes,
    }
    return {"token": token, "order": order, "routes": routes, "payload": payload,
            "notes": notes, "warnings": warnings, "wind": wind_ctx,
            "timeline": timeline, "when_str": when_str, "meta": meta}


# Short share links (/s/<id>): the Claude connector's map links. The share data (the
# same #fragment a normal share link carries) is kept in a file for SHORT_TTL_S. Only
# the server makes them (no public endpoint creates one). Render's free disk is wiped
# on every deploy, so a copy goes to the store (windroute/store.py) when it's set up;
# without it a link lasts SHORT_TTL_S or until the next deploy.
SHORT_DIR = Path(os.environ.get("SHORT_LINK_DIR", Path(__file__).parent / "data" / "shares"))
SHORT_TTL_S = 7 * 24 * 3600
SHORT_ID = re.compile(r"^[A-Za-z0-9_-]{8}$")


def store_short_link(fragment: str) -> str:
    """Keep a share fragment and return its short id (8 url-safe characters)."""
    SHORT_DIR.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for p in SHORT_DIR.glob("*.txt"):             # sweep expired links
        try:
            if now - p.stat().st_mtime > SHORT_TTL_S:
                p.unlink()
        except OSError:
            pass
    while True:
        sid = secrets.token_urlsafe(6)            # 8 characters
        path = SHORT_DIR / f"{sid}.txt"
        if not path.exists():
            path.write_text(fragment, encoding="ascii")
            store.put_later({f"link:{sid}": fragment}, SHORT_TTL_S)
            return sid


def _short_fragment(sid) -> str | None:
    """The share data behind a short id, from the file or else the store."""
    if not SHORT_ID.match(sid):
        return None
    path = SHORT_DIR / f"{sid}.txt"
    if path.is_file():
        old = time.time() - path.stat().st_mtime > SHORT_TTL_S
        return None if old else path.read_text(encoding="ascii").strip()
    # anyone can try ids here: cap how many reach the store, whoever asks
    if not store.enabled() or _rate_limited("short-link-store"):
        return None
    found = store.get(f"link:{sid}")
    return found if isinstance(found, str) else None


@app.route("/s/<sid>")
def short_link(sid):
    """A short share link: redirect to the full /share#<fragment> page."""
    fragment = _short_fragment(sid)
    if fragment is None:
        return render_template("share.html"), 404     # share.js shows "link not found"
    return "", 302, {"Location": "/share#" + fragment,
                     "Cache-Control": "no-store"}


@app.route("/share")
def share():
    """A shared plan. The routes live in the link's #fragment (never sent to the
    server); the page decodes and draws them client-side."""
    return render_template("share.html")


# Route colors: the recommended route + alternatives (distinct and readable on the
# muted map in light and dark), then one shared color for the other candidates.
CLUB_MORE_CANDIDATES = 5     # club pages: routes listed under "More candidates"
ROUTE_COLORS = ["#2563eb", "#ea580c", "#0d9488", "#c026d3"]
CANDIDATE_COLOR = "#7c3aed"
# Card fields carried in the page payload (and so in share links).
SHARED_CARD_FIELDS = ("role", "name", "headline", "rank", "shape", "dist", "climb", "ride_time",
                      "verdict", "wind_score", "wind_line", "reasons", "gravel_pct",
                      "hwy_pct", "lane_pct", "unrideable_pct", "dlname", "turns",
                      "turns_per", "club_pct")


def _field_json(wind):
    """The hourly wind field for the map's wind animation (small: ~7 points x ~14
    hours), or None without a forecast."""
    f = wind.field
    if not (wind.known and f is not None):
        return None
    return {"points": [[round(a, 4), round(b, 4)] for a, b in f.points],
            "hours": [round(h, 3) for h in f.hours],
            "u": [[round(x, 2) for x in row] for row in f.u],
            "v": [[round(x, 2) for x in row] for row in f.v]}


_KM_RE = re.compile(r"(\d+(?:\.\d+)?) km\b")


def _climb(ascent_m, unit):
    """'151 ft' on a plan in miles, '46 m' on one in km."""
    return f"{ascent_m * 3.28084:.0f} ft" if unit == "mi" else f"{ascent_m:.0f} m"


def _when_short(t):
    """'Wed 7 AM': the ride's start for the phone header."""
    return f"{t:%a} {_clock(t).replace(':00', '')}"


def _card_reasons(reasons, unit, wind_line="", busy_pct=0.0):
    """Option bullets for a card: drop the 'N km, +M m, ~T' line (the card's stat
    chips already show distance/climb/time) and the ones that only repeat the card's
    wind line, its "Different shape" badge or its busy-road chip (shown from 5%), and
    put distances in the plan's unit."""
    busy = re.compile(rf"{busy_pct:.0f}% on (busy|fast) ") if busy_pct >= 5 else None
    out = [r for r in reasons if not re.match(r"\d+(?:\.\d+)? km, \+", r)
           and not (wind_line and r == f"good wind line: {wind_line}")
           and not r.startswith("a different option - ")
           and not (busy and busy.match(r))]
    if unit == "mi":
        out = [_KM_RE.sub(lambda m: f"{float(m.group(1)) / 1.609344:.1f} mi", r) for r in out]
    return out


def _clock(t):
    """'6:00 AM' (no leading zero, portable across platforms)."""
    return f"{t.hour % 12 or 12}:{t:%M} {'AM' if t.hour < 12 else 'PM'}"


def _parse_iso(text):
    try:
        return dt.datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None


def _wind_timeline(result, order):
    """Hourly wind at the start across the top pick's ride time:
    [{time, deg, mph, from}, ...]. Empty without a forecast field."""
    wind = result.wind
    if not (wind.known and wind.field is not None and order):
        return []
    top = order[0]
    hours = max(1, math.ceil(top.ride_hours or 1.0))
    lat, lng = top.coords[0]
    base = result.when.replace(minute=0, second=0, microsecond=0)
    out = []
    for h in range(hours + 1):
        t = base + dt.timedelta(hours=h)
        deg, mph = wind.field.at(lat, lng, (t - result.when).total_seconds() / 3600)
        out.append({"time": _clock(t).replace(":00", ""), "deg": round(deg),
                    "mph": round(mph, 1), "from": engine.compass_label(deg),
                    "h": round((t - result.when).total_seconds() / 3600, 3)})
    return out


# "Send to Ride with GPS" uploads into one account (the owner's separate projects
# account), so it only exists when the host has that account's API key + auth token
# (Render secrets). RWGPS_SEND_PASSPHRASE is optional: set it and the button asks for it,
# so visitors of the public site can't fill the account. Uploads are made public so the
# owner's personal account can open and copy them.
GPX_NAME = re.compile(r"^[0-9a-f]{8}-\d{1,2}\.gpx$")
_rwgps_sent: dict[str, str] = {}         # gpx file -> route url, so a re-click can't duplicate


def _rwgps_config():
    """(api_key, auth_token, passphrase or "") when sending is set up, else None."""
    creds = rwgps.Credentials.load()
    phrase = os.environ.get("RWGPS_SEND_PASSPHRASE", "")
    return (creds.api_key, creds.auth_token, phrase) if creds.ok else None


class RwgpsSendError(RuntimeError):
    """A Ride with GPS upload failed; the message is safe to show."""


def send_to_rwgps(data: bytes, name: str, desc: str, filename: str, cfg=None) -> dict:
    """Upload a GPX/TCX to the projects Ride with GPS account: {"url", "note"}.
    Raises RwgpsSendError with a rider-readable message. Used by /rwgps/send and the
    MCP `send_to_rwgps` tool."""
    cfg = cfg or _rwgps_config()
    if cfg is None:
        raise RwgpsSendError("Sending to Ride with GPS isn't set up on this site.")
    api_key, auth_token = cfg[0], cfg[1]
    try:
        return rwgps.send_route(api_key, auth_token, data, name, desc, filename=filename)
    except rwgps.RwgpsError as exc:
        app.logger.warning("rwgps send failed: %s", exc)
        msg = str(exc)
        if "HTTP 401" in msg or "HTTP 403" in msg:
            msg = "Ride with GPS refused the saved login. The auth token may need renewing."
        elif "HTTP" in msg:
            msg = "Ride with GPS returned an error. Try again in a bit."
        raise RwgpsSendError(msg[:300]) from None
    except Exception:
        app.logger.exception("rwgps send failed")
        raise RwgpsSendError("Couldn't reach Ride with GPS. Try again in a bit.") from None


@app.route("/rwgps/send", methods=["POST"])
def rwgps_send():
    """Upload one generated GPX to the owner's Ride with GPS account."""
    cfg = _rwgps_config()
    if cfg is None:
        return jsonify(error="Sending to Ride with GPS isn't set up on this site."), 404
    api_key, auth_token, phrase = cfg
    body = request.get_json(silent=True) or {}
    if _rate_limited("rwgps:" + _client_ip()):
        return jsonify(error="Too many tries. Wait a few minutes."), 429
    given = str(body.get("passphrase", ""))
    if phrase and not hmac.compare_digest(given.encode(), phrase.encode()):
        return jsonify(error="Wrong passphrase.", passphrase=True), 403
    gpx = str(body.get("gpx", ""))
    if not GPX_NAME.match(gpx):
        return jsonify(error="Unknown route."), 400
    if gpx in _rwgps_sent:
        return jsonify(url=_rwgps_sent[gpx])
    path = OUT_DIR / gpx
    if not path.is_file():
        return jsonify(error="This route has expired. Plan it again to send it."), 410
    filename = str(body.get("filename", gpx))[:80]
    if path.with_suffix(".tcx").is_file():           # same route, plus turn cues
        path = path.with_suffix(".tcx")
        filename = filename.rsplit(".", 1)[0] + ".tcx"
    name = str(body.get("name", "")).strip()[:120] or "windroute route"
    desc = str(body.get("description", "")).strip()[:2000]
    try:
        route = send_to_rwgps(path.read_bytes(), name, desc, filename, cfg)
    except RwgpsSendError as exc:
        return jsonify(error=str(exc)), 502
    _rwgps_sent[gpx] = route["url"]
    return jsonify(url=route["url"], note=route.get("note", ""))


@app.route("/download/<path:name>")
def download(name):
    """Serve a generated GPX as a file download."""
    return send_from_directory(OUT_DIR, name, as_attachment=True)


def _open_browser(port):
    import webbrowser
    webbrowser.open(f"http://127.0.0.1:{port}")


if __name__ == "__main__":
    # HOST/PORT come from the environment so this one file runs both ways:
    #   - locally (defaults to 127.0.0.1:5000 and pops your browser), and
    #   - on your own box later (set HOST=0.0.0.0 to expose it on your network).
    # A hosted free service instead runs a production server (see Procfile:
    # `waitress-serve webapp:app`), which imports `app` and never reaches this block.
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "5000"))
    if host in ("127.0.0.1", "localhost"):           # local dev convenience
        threading.Timer(1.0, lambda: _open_browser(port)).start()
    app.run(host=host, port=port, debug=False)
