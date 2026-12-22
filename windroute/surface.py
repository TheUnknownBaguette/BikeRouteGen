"""Pluggable road-surface sources.

The ORS directions response already carries bucketed `surface` extras
(see `routing._surface_fractions`) — that's the zero-cost baseline. This module
adds an OpenStreetMap / Overpass source that reads the finer `surface`,
`tracktype`, and `smoothness` tags directly, which tend to cover the county and
township roads gravel riders actually care about better than ORS's buckets.

A source takes a route polyline ([(lat, lng), ...]) and returns
(paved_frac, unpaved_frac), or None when it has no usable data for that route —
so a front-end can fall back to the ORS baseline.
"""
from __future__ import annotations

import concurrent.futures
import logging
import math
import re
import threading
import time
from collections import namedtuple
from dataclasses import dataclass

import requests

from . import store
from .geocode import USER_AGENT
from .geometry import _bearing, _haversine_km

log = logging.getLogger("windroute.overpass")
LOG_EVERY_S = 60.0                        # one warning per mirror per minute at most
_last_logged: dict = {}


def _log_failure(url, reason):
    """Say on the host's log which mirror failed and why (rate-limited), so a run of
    'speed limits still loading' notes can be traced to an Overpass outage."""
    host = url.split("/")[2] if "//" in url else url
    now = time.monotonic()
    if now - _last_logged.get(host, -LOG_EVERY_S) >= LOG_EVERY_S:
        _last_logged[host] = now
        log.warning("Overpass %s failed: %s", host, str(reason)[:200])

OVERPASS_URL = "https://overpass-api.de/api/interpreter"

# Overpass mirrors tried in order (work-plan Task 5 hardening). The main instance
# (overpass-api.de) frequently 504s under load; the others answer the same query
# when it's down. Every Overpass read in the project (surface, regions, zones) goes
# through `overpass_json` so one flaky endpoint doesn't sink a plan.
#
# overpass.openstreetmap.fr (2026-12-19) answered our real reads in ~2 s with the same
# ways as mail.ru (13 s) while overpass-api.de was "at capacity" (429) and kumi's
# database was missing; it runs overpass-rust, so a query feature it lacks shows up
# as a failure here and the next mirror takes over.
OVERPASS_MIRRORS = (
    OVERPASS_URL,
    "https://overpass.openstreetmap.fr/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)


# Mirror health: a mirror that just failed or timed out goes to the back of the line
# for a while, so the next read doesn't spend its whole budget waiting on it again
# (overpass.kumi.systems timed out on every read for most of 2026-10-12).
MIRROR_COOLDOWN_S = 600
_mirror_failed: dict = {}                 # url -> time.monotonic() of its last failure
_mirror_lock = threading.Lock()
_overpass_pool = concurrent.futures.ThreadPoolExecutor(max_workers=12)


class OverpassIncomplete(ValueError):
    """Overpass answered 200 but says the query didn't finish (a server-side
    timeout or out-of-memory "runtime error" remark). The elements are partial or
    missing, so this is a failure, not an empty result: never cache it."""


class OverpassTooBig(OverpassIncomplete):
    """The query needs more memory than it declares (`maxsize`). That's our query, not a
    sick server: every mirror would say the same, so ask for a smaller area instead."""


def _incomplete(text):
    text = str(text).strip()[:200]
    return (OverpassTooBig if "out of memory" in text.lower() else OverpassIncomplete)(text)


def _mirror_order(url=None):
    """Mirrors to try: `url` first if given, then the rest; recently failed last."""
    urls = [url] + [m for m in OVERPASS_MIRRORS if m != url] if url else list(OVERPASS_MIRRORS)
    now = time.monotonic()
    with _mirror_lock:
        sick = {u for u, t in _mirror_failed.items() if now - t < MIRROR_COOLDOWN_S}
    return sorted(urls, key=lambda u: u in sick)          # stable: healthy ones first


OUTAGE_S = 180.0


def servers_down() -> bool:
    """True when every mirror's last answer was a failure, all in the last OUTAGE_S: a plan
    shouldn't wait on them. Lookups still run, and the first good answer ends it."""
    now = time.monotonic()
    with _mirror_lock:
        return all(now - _mirror_failed.get(u, -OUTAGE_S) < OUTAGE_S for u in OVERPASS_MIRRORS)


def _mark_mirror(url, ok):
    with _mirror_lock:
        if ok:
            _mirror_failed.pop(url, None)
        else:
            _mirror_failed[url] = time.monotonic()


def _error_page_text(body):
    """The message in an Overpass HTML error page ("Error: runtime error: ..."), or
    the start of the body when there's no such line."""
    text = re.sub(r"<[^>]+>", " ", body or "")
    m = re.search(r"Error\s*:\s*(.+)", text)
    return " ".join((m.group(1) if m else text).split())[:200]


def _post_overpass(url, query, wait):
    """One mirror request. Anything but a finished JSON answer raises, so a broken
    mirror (an HTML error page sent as 200 OK, a partial answer) counts as failed and
    the next mirror is asked at once."""
    resp = requests.post(url, data={"data": query}, timeout=wait,
                         headers={"User-Agent": USER_AGENT})
    resp.raise_for_status()
    try:
        data = resp.json()
    except ValueError:
        raise _incomplete(f"not JSON: {_error_page_text(resp.text)}") from None
    if not isinstance(data, dict) or not isinstance(data.get("elements"), list):
        raise OverpassIncomplete("answer has no elements list")
    remark = str(data.get("remark") or "")
    if "runtime error" in remark.lower():
        raise _incomplete(remark)
    return data["elements"]


def overpass_json(query, timeout=90, url=None, deadline_s=None, hedge_s=None):
    """POST an Overpass query, trying mirrors until one answers.

    Returns the parsed ``elements`` list. If `url` is given it's tried first (then
    the other mirrors as fallback); otherwise all mirrors are tried, healthy ones
    first. Raises the last error only if EVERY endpoint fails, so a single 504 /
    timeout no longer kills a read. `deadline_s` caps the total time across mirrors
    (for optional reads that must not hold up a plan).

    `hedge_s`: when a mirror hasn't answered after this many seconds, ALSO ask the
    next one and take whichever answers first. Only for small reads a plan waits
    on; heavy optional reads leave it None (one mirror at a time) so we don't
    double the load we put on these free, shared servers.

    A read with a `deadline_s` that saw every mirror turn it away quickly (429 "at
    capacity", 504, an error page) goes round once more after a short pause while
    there's time left: busy mirrors often let the same query in seconds later.
    """
    start = time.monotonic()
    try:
        return _overpass_round(_mirror_order(url), query, timeout, deadline_s,
                               hedge_s, start)
    except OverpassTooBig:
        raise                             # the same query can't do better elsewhere
    except (requests.RequestException, ValueError, RuntimeError) as exc:
        if _refused_as_bad(exc):
            log.error("Overpass rejected our query (HTTP 400): this is a BUG in the "
                      "query, not an outage: %s", " ".join(query.split())[:300])
            raise                         # asking again can't help
        log.warning("Overpass OUTAGE: no mirror answered (%s)", type(exc).__name__)
        left = (None if deadline_s is None
                else deadline_s - (time.monotonic() - start) - RETRY_PAUSE_S)
        if left is None or left < RETRY_MIN_LEFT_S:
            raise
    time.sleep(RETRY_PAUSE_S)
    return _overpass_round(_mirror_order(url), query, timeout, left, hedge_s,
                           time.monotonic())


def _refused_as_bad(exc) -> bool:
    """True for HTTP 400: the server read our query and it's malformed. Everything else
    (429, 504, timeouts, error pages) is the server's trouble."""
    return getattr(getattr(exc, "response", None), "status_code", None) == 400


RETRY_PAUSE_S = 1.5          # before the second round of a deadline read
RETRY_MIN_LEFT_S = 4.0       # no second round with less time than this left


def _overpass_round(urls, query, timeout, deadline_s, hedge_s, start):
    """Ask `urls` in turn (hedged when `hedge_s`), as `overpass_json` describes."""
    pending: dict = {}                    # future -> url
    last_exc = None
    nxt = 0
    launch = True                         # start the next mirror on this pass?

    def budget():
        wait = timeout + 15
        if deadline_s is not None:
            wait = min(wait, deadline_s - (time.monotonic() - start))
        return wait

    while True:
        if launch and nxt < len(urls):
            wait = budget()
            if wait > 1:
                pending[_overpass_pool.submit(_post_overpass, urls[nxt], query, wait)] = urls[nxt]
                nxt += 1
            else:
                nxt = len(urls)           # out of time: don't start any more
        if not pending:
            break
        more = nxt < len(urls)
        limit = budget() if deadline_s is not None else None
        if hedge_s is not None and more:
            limit = hedge_s if limit is None else min(limit, hedge_s)
        done, _ = concurrent.futures.wait(pending, timeout=limit,
                                          return_when=concurrent.futures.FIRST_COMPLETED)
        launch = hedge_s is not None      # nothing back in time: hedge onto the next
        for fut in done:
            u = pending.pop(fut)
            try:
                elements = fut.result()
            except OverpassTooBig:
                _mark_mirror(u, ok=True)  # it's up and answering
                raise
            except (requests.RequestException, ValueError) as exc:
                _mark_mirror(u, ok=False)
                _log_failure(u, f"{type(exc).__name__}: {exc}")
                last_exc = last_exc if _refused_as_bad(last_exc) else exc
                launch = True
                continue
            _mark_mirror(u, ok=True)
            # A mirror asked BEFORE the winner and still silent goes to the back of
            # the line, so the next read doesn't wait on it first (overpass-api.de
            # took requests and never answered, 2026-12-19). One asked after the
            # winner just hadn't had its chance yet.
            for slow in pending.values():
                if urls.index(slow) < urls.index(u):
                    _mark_mirror(slow, ok=False)
                    _log_failure(slow, "slower than another mirror")
            return elements
        if not done and deadline_s is not None and budget() <= 1:
            break                         # past the deadline; leave the stragglers
        if not done and hedge_s is None:
            break                         # sequential read ran out of time
    for u in pending.values():            # still out when time ran out
        _mark_mirror(u, ok=False)
        _log_failure(u, "no answer before the deadline")
    if last_exc is None and pending:
        last_exc = requests.Timeout("Overpass didn't answer before the deadline")
    raise last_exc if last_exc else RuntimeError("no Overpass endpoint available")

# OSM surface values -> paved / unpaved. Unknown or untagged is treated as
# paved, matching the ORS path's default.
UNPAVED_SURFACES = {
    "unpaved", "gravel", "fine_gravel", "compacted", "dirt", "earth", "ground",
    "grass", "grass_paver", "sand", "mud", "pebblestone", "rock", "woodchips",
    "clay", "salt", "snow", "ice",
}
PAVED_SURFACES = {
    "paved", "asphalt", "concrete", "concrete:plates", "concrete:lanes",
    "paving_stones", "sett", "cobblestone", "unhewn_cobblestone", "metal",
    "wood", "chipseal", "bricks", "brick",
}


# OSM cycleway=* values that mean "there's an on-road bike lane here". These are
# tagged on the ROAD way itself (not a separate geometry), so ORS waytype can't
# see them — only a direct OSM read can. highway=cycleway (a separate path) is
# deliberately excluded: that's counted as a path via ORS waytype, not a lane.
BIKELANE_CYCLEWAY_VALUES = {
    "lane", "track", "opposite_lane", "opposite_track", "shared_lane",
    "buffered_lane", "share_busway", "opposite_share_busway", "shoulder",
    "crossing", "yes",
}
# highway classes where bicycle=designated counts as a lane-grade signal (i.e.
# real roads, not footways/paths/cycleways which are handled elsewhere).
_ROAD_HIGHWAYS = {
    "primary", "secondary", "tertiary", "unclassified", "residential",
    "primary_link", "secondary_link", "tertiary_link", "living_street",
    "service", "road",
}

# Waytype classes, the OSM analog of the ORS waytype codes used in scoring.
# ORS doesn't run on an imported GPS track, so busy_frac / path_frac for trips
# come from these instead. BUSY = the arterial/US-highway class ORS calls "State
# Road" (waytype 1); in OSM those are trunk/primary (+ motorway, which bikes
# can't use but is harmless to list). PATH = separated multiuse trails
# (ORS waytypes 4/6/7): highway=path/footway/cycleway as their own geometry.
BUSY_HIGHWAYS = {
    "motorway", "motorway_link", "trunk", "trunk_link",
    "primary", "primary_link",
}
PATH_HIGHWAYS = {"path", "footway", "cycleway"}


def _waytype_kind(tags: dict) -> str | None:
    """'busy' / 'path' / None from a way's highway tag (see BUSY/PATH_HIGHWAYS)."""
    hw = (tags.get("highway") or "").lower()
    if hw in BUSY_HIGHWAYS:
        return "busy"
    if hw in PATH_HIGHWAYS:
        return "path"
    return None


def _is_bikelane(tags: dict) -> bool:
    """True if a road carries an on-road bike lane/track (cycleway=* on the road).

    Excludes highway=cycleway (a separate path, counted via ORS waytype).
    """
    if (tags.get("highway") or "").lower() == "cycleway":
        return False
    for key in ("cycleway", "cycleway:both", "cycleway:left", "cycleway:right"):
        if (tags.get(key) or "").lower() in BIKELANE_CYCLEWAY_VALUES:
            return True
    if ((tags.get("bicycle") or "").lower() == "designated"
            and (tags.get("highway") or "").lower() in _ROAD_HIGHWAYS):
        return True
    return False


# Gravel QUALITY buckets (work-plan Task 3c). "good" gravel is pleasant to ride;
# "bad" is effectively unrideable on skinny-ish tyres and is hard-avoided for BOTH
# ride types (you don't want deep mud/loose ground on a road OR a gravel ride).
GOOD_GRAVEL_SURFACES = {"fine_gravel", "compacted"}
UNRIDEABLE_SURFACES = {"ground", "mud", "sand"}
UNRIDEABLE_SMOOTHNESS = {"very_bad", "horrible", "very_horrible", "impassable"}


def classify_quality_tags(tags: dict) -> str | None:
    """'good' (nice gravel) / 'bad' (unrideable) / None, from finer OSM tags.

    Bad wins over good (safety first): a way tagged both ways reads as bad. Driven
    by `surface` subtype, `tracktype` grade, and `smoothness`.
    """
    surf = (tags.get("surface") or "").lower()
    tt = (tags.get("tracktype") or "").lower()
    sm = (tags.get("smoothness") or "").lower()
    if surf in UNRIDEABLE_SURFACES or tt == "grade5" or sm in UNRIDEABLE_SMOOTHNESS:
        return "bad"
    if surf in GOOD_GRAVEL_SURFACES or tt in {"grade2", "grade3"}:
        return "good"
    return None


def classify_tags(tags: dict) -> str | None:
    """'paved' / 'unpaved' / None(unknown) from a way's OSM tags."""
    surf = (tags.get("surface") or "").lower()
    if surf in UNPAVED_SURFACES:
        return "unpaved"
    if surf in PAVED_SURFACES:
        return "paved"

    tt = (tags.get("tracktype") or "").lower()
    if tt:
        # grade1 is solid/compacted (often paved-like); grade2-5 get looser.
        return "paved" if tt == "grade1" else "unpaved"

    sm = (tags.get("smoothness") or "").lower()
    if sm:
        return "paved" if sm in {"excellent", "good", "intermediate"} else "unpaved"

    return None


# --------------------------------------------------------------------------- #
# Geometry helpers (no extra deps — local equirectangular approximation)
# --------------------------------------------------------------------------- #
def _cells_along(a, b, cell_deg):
    """Every grid cell (lat // cell_deg, lng // cell_deg) a segment a->b passes.
    Indexes must file a segment under all of them: straight rural roads often have
    nodes far apart (a quarter of the busy-road length around Champaign is on
    segments over 330 m), and lookups only search the cells around a point."""
    steps = max(1, int(max(abs(b[0] - a[0]), abs(b[1] - a[1])) / (cell_deg / 2)))
    return {(int((a[0] + (b[0] - a[0]) * k / steps) // cell_deg),
             int((a[1] + (b[1] - a[1]) * k / steps) // cell_deg))
            for k in range(steps + 1)}


def _pt_seg_dist_m(p, a, b) -> float:
    """Distance in metres from point p to segment a-b, all (lat, lng)."""
    lat0 = math.radians(p[0])
    mlat = 111_320.0
    mlng = 111_320.0 * math.cos(lat0)
    ax, ay = (a[1] - p[1]) * mlng, (a[0] - p[0]) * mlat
    bx, by = (b[1] - p[1]) * mlng, (b[0] - p[0]) * mlat
    dx, dy = bx - ax, by - ay
    seg2 = dx * dx + dy * dy
    if seg2 <= 0:
        return math.hypot(ax, ay)
    t = -(ax * dx + ay * dy) / seg2
    t = 0.0 if t < 0 else 1.0 if t > 1 else t
    return math.hypot(ax + t * dx, ay + t * dy)


def _bbox(coords, pad_deg=0.01):
    lats = [c[0] for c in coords]
    lngs = [c[1] for c in coords]
    return min(lats) - pad_deg, min(lngs) - pad_deg, max(lats) + pad_deg, max(lngs) + pad_deg


# --------------------------------------------------------------------------- #
# Overpass source
# --------------------------------------------------------------------------- #
class OverpassSurface:
    """Classify route surface from OSM tags fetched via Overpass.

    Usage:
        src = OverpassSurface().build([c.coords for c in candidates])  # one query
        paved, unpaved = src.classify(candidate.coords) or (None, None)
    """
    name = "osm-overpass"

    def __init__(self, match_threshold_m=30.0, cell_deg=0.003,
                 timeout=90, url=OVERPASS_URL):
        self.match_threshold_m = match_threshold_m
        self.cell_deg = cell_deg
        self.timeout = timeout
        self.url = url
        self._grid: dict | None = None      # cell -> [(cls, a, b), ...]  (surface)
        self._bike_grid: dict | None = None  # cell -> [(True, a, b), ...] (bike lanes)
        self._way_grid: dict | None = None   # cell -> [(kind, a, b), ...] (busy/path)
        self._quality_grid: dict | None = None  # cell -> [(qual, a, b), ...] (good/bad)
        self.way_count = 0
        self.bikelane_count = 0
        self.waytype_count = 0
        self.quality_count = 0

    # -- index construction -------------------------------------------------- #
    def build(self, coords_lists):
        """Fetch surface-tagged ways for the union bbox of several routes once."""
        all_coords = [pt for coords in coords_lists for pt in coords]
        if not all_coords:
            return self
        s, w, n, e = _bbox(all_coords)
        bb = f"({s},{w},{n},{e})"
        busy_re = "|".join(sorted(BUSY_HIGHWAYS))
        path_re = "|".join(sorted(PATH_HIGHWAYS))
        query = (
            f"[out:json][timeout:{self.timeout}];"
            f'(way["highway"]["surface"]{bb};'
            f'way["highway"]["tracktype"]{bb};'
            f'way["highway"]["smoothness"]{bb};'
            f'way["highway"]["cycleway"]{bb};'
            f'way["highway"]["cycleway:left"]{bb};'
            f'way["highway"]["cycleway:right"]{bb};'
            f'way["highway"]["cycleway:both"]{bb};'
            f'way["highway"]["bicycle"="designated"]{bb};'
            f'way["highway"~"^({busy_re})$"]{bb};'
            f'way["highway"~"^({path_re})$"]{bb};);'
            f"out tags geom;"
        )
        elements = overpass_json(query, self.timeout, self.url)

        grid: dict = {}
        bike_grid: dict = {}
        way_grid: dict = {}
        quality_grid: dict = {}
        count = bike_count = waytype_count = quality_count = 0
        for el in elements:
            tags = el.get("tags", {})
            cls = classify_tags(tags)
            is_lane = _is_bikelane(tags)
            kind = _waytype_kind(tags)
            qual = classify_quality_tags(tags)
            if cls is None and not is_lane and kind is None and qual is None:
                continue
            geom = el.get("geometry") or []
            if len(geom) < 2:
                continue
            pts = [(g["lat"], g["lon"]) for g in geom]
            for a, b in zip(pts, pts[1:]):
                if cls is not None:
                    self._add_segment(grid, (cls, a, b))
                if is_lane:
                    self._add_segment(bike_grid, (True, a, b))
                if kind is not None:
                    self._add_segment(way_grid, (kind, a, b))
                if qual is not None:
                    self._add_segment(quality_grid, (qual, a, b))
            if cls is not None:
                count += 1
            if is_lane:
                bike_count += 1
            if kind is not None:
                waytype_count += 1
            if qual is not None:
                quality_count += 1

        self._grid = grid
        self._bike_grid = bike_grid
        self._way_grid = way_grid
        self._quality_grid = quality_grid
        self.way_count = count
        self.bikelane_count = bike_count
        self.waytype_count = waytype_count
        self.quality_count = quality_count
        return self

    def _cell(self, lat, lng):
        return int(lat / self.cell_deg), int(lng / self.cell_deg)

    def _add_segment(self, grid, seg):
        """Register a segment in every grid cell it passes through."""
        _, a, b = seg
        steps = int(max(abs(a[0] - b[0]), abs(a[1] - b[1])) / self.cell_deg) + 1
        seen = set()
        for k in range(steps + 1):
            t = k / steps
            cell = self._cell(a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
            if cell not in seen:
                seen.add(cell)
                grid.setdefault(cell, []).append(seg)

    # -- classification ------------------------------------------------------ #
    def classify(self, coords):
        """Return (paved_frac, unpaved_frac) or None if no index / no length."""
        if not self._grid:
            return None
        paved = unpaved = 0.0
        for a, b in zip(coords, coords[1:]):
            d = _haversine_km(a, b)
            if d <= 0:
                continue
            mid = ((a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0)
            if self._nearest_class(mid) == "unpaved":
                unpaved += d
            else:
                paved += d                      # paved OR unknown -> paved default
        total = paved + unpaved
        if total <= 0:
            return None
        return paved / total, unpaved / total

    def classify_bikelane(self, coords):
        """Fraction of the route running along a road with an on-road bike lane.

        Returns None if no bike-lane index was built. Each route segment whose
        midpoint sits within `match_threshold_m` of a lane-tagged road counts.
        """
        if not self._bike_grid:
            return None
        total = lane = 0.0
        for a, b in zip(coords, coords[1:]):
            d = _haversine_km(a, b)
            if d <= 0:
                continue
            total += d
            mid = ((a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0)
            if self._nearest_in(self._bike_grid, mid):
                lane += d
        if total <= 0:
            return None
        return lane / total

    def classify_waytype(self, coords):
        """Return (busy_frac, path_frac) or None if no waytype index was built.

        The OSM analog of ORS busy_frac/path_frac for an imported track: each
        route segment whose midpoint nearest-matches a busy arterial / a
        separated path counts toward that fraction. A segment matching neither
        (the quiet back roads we want) counts toward neither.
        """
        if not self._way_grid:
            return None
        total = busy = path = 0.0
        for a, b in zip(coords, coords[1:]):
            d = _haversine_km(a, b)
            if d <= 0:
                continue
            total += d
            mid = ((a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0)
            kind = self._nearest_kind(mid)
            if kind == "busy":
                busy += d
            elif kind == "path":
                path += d
        if total <= 0:
            return None
        return busy / total, path / total

    def path_run_frac(self, coords):
        """Longest *contiguous* path run as a fraction of the route, or None.

        The connector-vs-destination signal (the OSM analog of
        engine._waytype_run_km): a route segment counts as path when its midpoint
        nearest-matches a separated path. Short stretches between roads stay small;
        one long unbroken path run (e.g. an out-and-back on a trail) shows up big."""
        if not self._way_grid:
            return None
        total = best = cur = 0.0
        for a, b in zip(coords, coords[1:]):
            d = _haversine_km(a, b)
            if d <= 0:
                continue
            total += d
            mid = ((a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0)
            if self._nearest_kind(mid) == "path":
                cur += d
                best = max(best, cur)
            else:
                cur = 0.0
        if total <= 0:
            return None
        return best / total

    def classify_quality(self, coords):
        """Return (good_gravel_frac, unrideable_frac) or None if no quality index.

        Quality grading (work-plan Task 3c): good gravel (fine_gravel/compacted/
        tracktype grade2-3) is pleasant; "bad" (mud/ground/sand/grade5/awful
        smoothness) is effectively unrideable and hard-avoided for both ride types.
        Fractions are over the whole route, so they sum to <= 1 (the rest is
        unknown-quality or paved).
        """
        if not self._quality_grid:
            return None
        total = good = bad = 0.0
        for a, b in zip(coords, coords[1:]):
            d = _haversine_km(a, b)
            if d <= 0:
                continue
            total += d
            mid = ((a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0)
            q = self._nearest_quality(mid)
            if q == "good":
                good += d
            elif q == "bad":
                bad += d
        if total <= 0:
            return None
        return good / total, bad / total

    def coverage(self, coords):
        """Fraction of the route within match range of a SURFACE-tagged way (0..1).

        The data-confidence signal (work-plan Task 5): low coverage means OSM has
        sparse surface tagging here, so the paved/unpaved/gravel estimates are
        low-confidence and the caller should say so. None if no index was built.
        """
        if self._grid is None:
            return None
        total = covered = 0.0
        for a, b in zip(coords, coords[1:]):
            d = _haversine_km(a, b)
            if d <= 0:
                continue
            total += d
            mid = ((a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0)
            if self._nearest_class(mid) is not None:
                covered += d
        return covered / total if total > 0 else None

    def _nearest_value(self, grid, p):
        """The value tagged on the closest segment in `grid` within match_threshold_m
        of point p (searching p's cell and the 8 around it), or None."""
        ci, cj = self._cell(*p)
        best_d, best = self.match_threshold_m, None
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for val, a, b in grid.get((ci + di, cj + dj), ()):
                    dist = _pt_seg_dist_m(p, a, b)
                    if dist < best_d:
                        best_d, best = dist, val
        return best

    def _nearest_quality(self, p):
        return self._nearest_value(self._quality_grid, p)

    def _nearest_kind(self, p):
        return self._nearest_value(self._way_grid, p)

    def _nearest_class(self, p):
        return self._nearest_value(self._grid, p)

    def _nearest_in(self, grid, p):
        """True if any segment in `grid` is within match_threshold_m of point p."""
        ci, cj = self._cell(*p)
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for _, a, b in grid.get((ci + di, cj + dj), ()):
                    if _pt_seg_dist_m(p, a, b) < self.match_threshold_m:
                        return True
        return False


# --------------------------------------------------------------------------- #
# Fast / multi-lane roads (GAME_PLAN item 4): OSM speed limits and lane counts
# --------------------------------------------------------------------------- #
# ORS only knows road class, so a 55 mph two-lane county highway (Gougar Rd near
# Mokena: ORS suitability 7, same as a quiet county road) looks fine to it. OSM
# `maxspeed` / `lanes` fill that gap wherever they're mapped (most US suburbs and
# much of Europe); where they aren't, nothing is penalized.
FAST_MPH = 45.0         # a 40 mph road (Lincoln Ave, Urbana) is one the owner rides
MANY_LANES = 4
ROAD_HIGHWAYS = ("trunk", "trunk_link", "primary", "primary_link", "secondary",
                 "secondary_link", "tertiary", "tertiary_link", "unclassified",
                 "residential", "road")
# Minor road classes: a speed limit alone doesn't make these busy. Rural Illinois
# county roads are posted 55 mph by default and OSM classes them residential /
# unclassified (CR 900 E, Duncan Rd north of Champaign, Rising Rd), and those are the
# quiet roads a rider wants (found 2026-12-17: they were up to ~18% of a route's
# "fast" charge around Champaign). Four or more lanes still count on any class.
MINOR_HIGHWAYS = ("unclassified", "residential", "road")
SPEED_HIGHWAYS = tuple(h for h in ROAD_HIGHWAYS if h not in MINOR_HIGHWAYS)


# Numbered routes (owner, 2026-10-12): a state or US route number says "main road"
# whatever its speed limit — IL 47 at 55 mph got through as just another arterial.
# Read from the OSM `ref` on trunk/primary/secondary ways. County numbers (CR 900E,
# CH 1) are skipped: OSM tags some quiet county roads as secondary, and those are
# the roads the owner rides. Outside the US the road class decides: trunk/primary
# with a ref is a national route, secondary a regional (state-level) one.
MAIN_HIGHWAYS = ("trunk", "trunk_link", "primary", "primary_link", "secondary",
                 "secondary_link")
TOWN_MAX_MPH = 35.0     # a state route posted at or below this is running through town
_COUNTY_REF = re.compile(r"^(CR|CH|C\.R\.|CO\s*RD|COUNTY)\b", re.I)
_NATIONAL_REF = re.compile(r"^(US|I)[\s-]*\d", re.I)            # US 150, I 57
# US state routes: a state's postal code (IL 47, CO 7) or the generic SR / SH /
# Michigan M- / Kansas K- forms. Other countries' refs fall back to road class.
_US_STATES = ("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN "
              "MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA "
              "WA WV WI WY DC SR SH M K").split()
_STATE_REF = re.compile(r"^(%s)[\s-]*\d+[A-Z]?$" % "|".join(_US_STATES), re.I)


def route_tier(tags: dict) -> str | None:
    """'national' (US / Interstate), 'state', 'town-state' (a state route posted
    <= TOWN_MAX_MPH) or None, from a way's OSM tags. The strongest of its refs wins."""
    hw = tags.get("highway") or ""
    if hw not in MAIN_HIGHWAYS:
        return None
    tier = None
    for ref in str(tags.get("ref") or "").split(";"):
        ref = ref.strip()
        if not ref or _COUNTY_REF.match(ref):
            continue
        if _NATIONAL_REF.match(ref):
            return "national"
        if _STATE_REF.match(ref):
            tier = "state"
        elif hw.startswith(("trunk", "primary")):
            return "national"
        else:
            tier = "state"
    if tier == "state":
        mph = maxspeed_mph(tags.get("maxspeed"))
        if mph is not None and mph <= TOWN_MAX_MPH:
            return "town-state"
    return tier


TIER_RANK = {None: 0, "town-state": 1, "state": 2, "national": 3}

# Bike markings (owner, 2026-10-12): a painted lane only matters on a busy road (it
# makes a main road rideable; a quiet street is fine without one), while sharrows
# earn a small bonus anywhere - enough to tip a direct marked street over a maze of
# side streets that ORS rates the same.
PAINTED_LANE_VALUES = ("lane", "track", "buffered_lane", "opposite_lane", "opposite_track")
SHARROW_VALUES = ("shared_lane", "share_busway", "opposite_share_busway")
_CYCLEWAY_KEYS = ("cycleway", "cycleway:both", "cycleway:left", "cycleway:right")


def bike_markings(tags: dict) -> tuple:
    """(painted lane?, sharrows?) on a road way, from its cycleway=* tags."""
    vals = {(tags.get(k) or "").lower() for k in _CYCLEWAY_KEYS}
    return bool(vals & set(PAINTED_LANE_VALUES)), bool(vals & set(SHARROW_VALUES))


def maxspeed_mph(value) -> float | None:
    """'55 mph' -> 55, '80' (km/h, the OSM default unit) -> 49.7, else None."""
    m = re.match(r"\s*(\d+(?:\.\d+)?)\s*(mph|km/h|kmh|kph)?\s*$", str(value or ""))
    if not m:
        return None
    n = float(m.group(1))
    return n if m.group(2) == "mph" else n / 1.609344


def is_fast_road(tags: dict) -> bool:
    """A road a cyclist shares with fast or heavy traffic, from its OSM tags."""
    if (tags.get("highway") or "") not in ROAD_HIGHWAYS:
        return False
    mph = maxspeed_mph(tags.get("maxspeed"))
    try:
        lanes = int(str(tags.get("lanes", "0")).split(";")[0])
    except ValueError:
        lanes = 0
    by_speed = (tags.get("highway") or "") not in MINOR_HIGHWAYS
    return (by_speed and mph is not None and mph >= FAST_MPH) or lanes >= MANY_LANES


def _road_keys(tags: dict) -> set:
    """Lower-cased name + ref tokens, to tell riding ON a road from a side path."""
    keys = set()
    for k in ("name", "ref"):
        for part in str(tags.get(k) or "").split(";"):
            part = part.strip().lower()
            if part:
                keys.add(part)
    return keys


# What the OSM index knows about the road a stretch is ON (see FastRoads.kind):
# fast?, numbered-route tier, painted bike lane?, sharrows?, trunk/primary/secondary?
RoadKind = namedtuple("RoadKind", "fast tier lane sharrow main",
                      defaults=(False, None, False, False, False))


# The road lookup a plan waits on. Overpass admits a query by the time and memory
# it DECLARES, and the default declaration is 512 MB: on a busy day (2026-10-12) that
# got 504 "too busy" from every mirror, while the same query declaring 32 MB (the
# answer is ~1-2 MB) was let in and answered in ~2 s every time. A short declared
# time limit helps admission the same way. Hedge onto a second mirror when one is slow.
FAST_QUERY_S = 12
FAST_MAXSIZE = 32 * 1024 * 1024
FAST_HEDGE_S = 6.0


class FastRoads:
    """Index of fast / multi-lane roads and numbered (state / US) routes around some
    routes, from one Overpass query.

    It also holds roads with painted bike lanes or sharrows. `fraction(coords,
    names)` is the share of a route ridden ON fast roads; `kind(p, name)` says what
    the road a stretch is on is (fast, numbered-route tier, bike markings). A route stretch counts only when it's within `match_m` of the road
    AND the route's road name (from ORS) matches the OSM name or ref, so a side path
    beside the road (common in suburbs) doesn't count as riding it.
    """

    def __init__(self, match_m=15.0, cell_deg=0.003):
        self.match_m = match_m
        self.cell_deg = cell_deg
        self._grid: dict = {}
        self.way_count = 0
        self.bbox = None                      # (s, w, n, e) this index covers, or ...
        self.tiles = None                     # ... the FAST_TILE_DEG tiles it was made from
        self._ways: list = []                 # what `add_way` was given, for the tile cache

    def _cell(self, lat, lng):
        return (int(lat // self.cell_deg), int(lng // self.cell_deg))

    def build(self, coords_lists, timeout=FAST_QUERY_S, deadline_s=30):
        pts = [p for coords in coords_lists for p in coords]
        if not pts:
            return self
        return self.build_bbox(*_bbox(pts), timeout=timeout, deadline_s=deadline_s)

    def covers(self, coords) -> bool:
        if self.tiles is not None:
            return _fast_tiles_on([coords]) <= self.tiles
        if self.bbox is None:
            return False
        s, w, n, e = self.bbox
        return all(s <= lat <= n and w <= lng <= e for lat, lng in coords)

    def build_bbox(self, s, w, n, e, timeout=FAST_QUERY_S, deadline_s=30):
        self.bbox = (s, w, n, e)
        bb = f"({s},{w},{n},{e})"
        hw = "|".join(ROAD_HIGHWAYS)
        speed_hw = "|".join(SPEED_HIGHWAYS)
        main = "|".join(MAIN_HIGHWAYS)
        marks = "|".join(PAINTED_LANE_VALUES + SHARROW_VALUES)
        # server-side prefilter (numbers >= 40, 4+ lanes, numbered main roads); the
        # exact tests are is_fast_road / route_tier
        query = (f"[out:json][timeout:{timeout}][maxsize:{FAST_MAXSIZE}];("
                 f'way["highway"~"^({speed_hw})$"]["maxspeed"~"^([4-9][0-9]|1[0-9][0-9])"]{bb};'
                 f'way["highway"~"^({hw})$"]["lanes"~"^([4-9]|1[0-9])"]{bb};'
                 f'way["highway"~"^({main})$"]["ref"]{bb};'
                 f'way["highway"~"^({hw})$"][~"^cycleway(:both|:left|:right)?$"~"^({marks})$"]{bb};);'
                 f"out tags geom;")
        for el in overpass_json(query, timeout, deadline_s=deadline_s, hedge_s=FAST_HEDGE_S):
            tags = el.get("tags", {})
            fast, tier = is_fast_road(tags), route_tier(tags)
            lane, sharrow = bike_markings(tags)
            if not (fast or tier or lane or sharrow):
                continue
            info = RoadKind(fast, tier, lane, sharrow,
                            (tags.get("highway") or "") in MAIN_HIGHWAYS)
            keys = _road_keys(tags)
            if not keys:
                continue                      # can't confirm we're on it; don't guess
            geom = [(g["lat"], g["lon"]) for g in el.get("geometry") or []]
            self.add_way(geom, keys, info)
        return self

    def add_way(self, geom, keys, info):
        for a, b in zip(geom, geom[1:]):
            for cell in _cells_along(a, b, self.cell_deg):
                self._grid.setdefault(cell, []).append((a, b, keys, info))
        self._ways.append((geom, keys, info))
        self.way_count += 1

    def kind(self, p, name) -> RoadKind:
        """What the road under the stretch at point p (ORS road name `name`) is:
        fast?, numbered-route tier, painted lane?, sharrows?, main-road class?"""
        name = (name or "").lower()
        if not name:
            return RoadKind()
        fast = lane = sharrow = main = False
        tier = None
        ci, cj = self._cell(*p)
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for a, b, keys, info in self._grid.get((ci + di, cj + dj), ()):
                    if (_pt_seg_dist_m(p, a, b) <= self.match_m
                            and any(k in name for k in keys)):
                        fast, lane = fast or info.fast, lane or info.lane
                        sharrow, main = sharrow or info.sharrow, main or info.main
                        if TIER_RANK[info.tier] > TIER_RANK[tier]:
                            tier = info.tier
        return RoadKind(fast, tier, lane, sharrow, main)

    def _on_fast(self, p, name):
        return self.kind(p, name).fast

    def fraction(self, coords, names) -> float:
        if len(coords) < 2:
            return 0.0
        names = names if names and len(names) == len(coords) else [""] * len(coords)
        total = fast = 0.0
        for i, (a, b) in enumerate(zip(coords, coords[1:])):
            d = _haversine_km(a, b)
            total += d
            mid = ((a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0)
            if self._on_fast(mid, names[i]):
                fast += d
        return fast / total if total > 0 else 0.0


# --------------------------------------------------------------------------- #
# Service roads ("weird roads", owner 2026-12-17): parking aisles, driveways,
# drive-throughs, alleys and unnamed service / farm-track ways. Routers treat them as
# ordinary streets, so a plan through C-U kept cutting through lots and up
# unpaved service roads (up to ~10% of a route, runs of 1-2 km). They're almost always
# UNNAMED in the routing data, so only the route's unnamed stretches are checked,
# against service ways fetched for the ~1 km tiles they pass through, after the
# routes are built (an area-wide read would be ~17,000 ways around Champaign alone).
# --------------------------------------------------------------------------- #
SERVICE_HIGHWAYS = ("service", "track")
SERVICE_MATCH_M = 12.0
SERVICE_QUERY_S = 10
SERVICE_STEP_M = 40.0         # a stretch is kept as points about this far apart
SERVICE_MIN_RUN_M = 60.0      # shorter unnamed bits (a crossing, a kink) aren't checked


def unnamed_runs(cands, path_waytypes=frozenset({4, 6, 7})):
    """Every candidate's unnamed, non-path stretches as point lists (deduplicated,
    thinned to ~SERVICE_STEP_M). The routing data names real streets and roads, so
    what's left unnamed is service ways, tracks, some rural roads and connectors."""
    runs, seen = [], set()
    for c in cands:
        names = c.road_names or []
        if len(names) != len(c.coords):
            continue
        cur = []
        for i in range(len(c.coords) - 1):
            n = names[i]
            if not str(n).strip() and getattr(n, "waytype", None) not in path_waytypes:
                if not cur:
                    cur.append(c.coords[i])
                cur.append(c.coords[i + 1])
            else:
                _add_run(cur, runs, seen)
                cur = []
        _add_run(cur, runs, seen)
    return runs


def _add_run(pts, runs, seen):
    if len(pts) < 2:
        return
    if sum(_haversine_km(a, b) for a, b in zip(pts, pts[1:])) * 1000 < SERVICE_MIN_RUN_M:
        return
    out, acc = [pts[0]], 0.0
    for a, b in zip(pts, pts[1:]):
        acc += _haversine_km(a, b) * 1000
        if acc >= SERVICE_STEP_M:
            out.append(b)
            acc = 0.0
    if out[-1] != pts[-1]:
        out.append(pts[-1])
    key = tuple((round(la, 4), round(lo, 4)) for la, lo in out)
    if key not in seen:                       # the same stretch in several routes
        seen.add(key)
        runs.append(out)


class ServiceRoads:
    """Service / track ways near some route stretches. `kind(p)` is the highway
    value ('service' / 'track') of a way within SERVICE_MATCH_M of point p, else
    None. Built from the shared tile cache (`service_roads_for`)."""

    def __init__(self, cell_deg=0.002):
        self.cell_deg = cell_deg
        self._grid: dict = {}
        self.way_count = 0

    def _cell(self, lat, lng):
        return (int(lat // self.cell_deg), int(lng // self.cell_deg))

    def add_ways(self, ways):
        """ways: [(highway, ((lat, lng), ...)), ...]."""
        for hwv, geom in ways:
            for a, b in zip(geom, geom[1:]):
                for cell in _cells_along(a, b, self.cell_deg):
                    self._grid.setdefault(cell, []).append((a, b, hwv))
            self.way_count += 1
        return self

    def kind(self, p):
        ci, cj = self._cell(*p)
        best = None
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for a, b, hwv in self._grid.get((ci + di, cj + dj), ()):
                    if _pt_seg_dist_m(p, a, b) <= SERVICE_MATCH_M:
                        if hwv == "service":
                            return "service"
                        best = hwv
        return best


# Service ways are fetched by ~1 km tile and kept for a week (they rarely change), so
# a replan or another plan nearby needs no lookup. Overpass answers plain boxes much
# faster than "near this line" searches (8 s vs 17 s on a slow day for the same set).
SERVICE_TILE_DEG = 0.01
SERVICE_TILE_TTL_S = 7 * 24 * 3600
SERVICE_TILE_MAX = 6000
SERVICE_TILES_PER_QUERY = 120
_service_tiles: dict = {}           # tile -> (stored_at, frozenset of way ids)
_service_ways: dict = {}            # way id -> (highway, geometry)
_service_lock = threading.Lock()


def _tiles_for_runs(runs):
    """Tiles a match radius around every run touches."""
    pad = SERVICE_MATCH_M / 111_000.0
    tiles = set()
    for run in runs:
        for a, b in zip(run, run[1:]):
            for dla in (-pad, pad):
                for dlo in (-pad, pad):
                    tiles |= _cells_along((a[0] + dla, a[1] + dlo), (b[0] + dla, b[1] + dlo),
                                          SERVICE_TILE_DEG)
    return tiles


# Tiles are stored in blocks of 10 x 10 (one key each), so a route's fifty-odd tiles cost
# one read and a few writes.
TILE_BLOCK = 10


def _block_key(kind, t):
    return f"{kind}:{t[0] // TILE_BLOCK},{t[1] // TILE_BLOCK}"


def _stored_tiles(kind, tiles) -> dict:
    """{tile: [stored_at, ...]} for the tiles the store has and that aren't too old."""
    found = {}
    blocks = store.get_many(sorted({_block_key(kind, t) for t in tiles})) if tiles else {}
    for t in tiles:
        row = (blocks.get(_block_key(kind, t)) or {}).get(f"{t[0]},{t[1]}")
        if row and time.time() - row[0] < STORED_MAP_S:
            found[t] = row
    return found


def _store_tiles(kind, rows: dict):
    """Add {tile: [stored_at, ...]} to their blocks, in the background."""
    if not store.enabled() or not rows:
        return

    def merge():
        blocks: dict = {}
        for t, row in rows.items():
            blocks.setdefault(_block_key(kind, t), {})[f"{t[0]},{t[1]}"] = row
        old = store.get_many(blocks)
        store.put_many({k: {**{t: r for t, r in (old.get(k) or {}).items()
                               if time.time() - r[0] < STORED_MAP_S}, **new}
                        for k, new in blocks.items()}, STORED_MAP_S)
    store.later(merge)


def _in_halves(fetch, tiles, deadline_s):
    """`fetch(tiles, deadline_s)`, in halves when that's too much for one query."""
    try:
        return fetch(tiles, deadline_s)
    except OverpassTooBig:
        if len(tiles) < 2:
            raise
    for part in (tiles[:len(tiles) // 2], tiles[len(tiles) // 2:]):
        _in_halves(fetch, part, deadline_s)


def _fetch_service_tiles(tiles, deadline_s):
    """One Overpass read for these tiles; stores each tile's ways in the cache."""
    hw = "|".join(SERVICE_HIGHWAYS)
    d = SERVICE_TILE_DEG
    boxes = "".join(f'way["highway"~"^({hw})$"]({i * d},{j * d},{(i + 1) * d},{(j + 1) * d});'
                    for i, j in tiles)
    query = (f"[out:json][timeout:{SERVICE_QUERY_S}][maxsize:{FAST_MAXSIZE}];("
             + boxes + ");out tags geom;")
    found = {t: set() for t in tiles}
    ways = {}
    for el in overpass_json(query, SERVICE_QUERY_S, deadline_s=deadline_s,
                            hedge_s=FAST_HEDGE_S):
        hwv = el.get("tags", {}).get("highway") or ""
        geom = tuple((g["lat"], g["lon"]) for g in el.get("geometry") or [])
        if hwv not in SERVICE_HIGHWAYS or len(geom) < 2:
            continue
        ways[el["id"]] = (hwv, geom)
        for a, b in zip(geom, geom[1:]):
            for t in _cells_along(a, b, d):
                if t in found:
                    found[t].add(el["id"])
    _keep_service_tiles({t: {w: ways[w] for w in ids} for t, ids in found.items()})
    now = int(time.time())
    _store_tiles("svc", {t: [now, [[w, ways[w][0], [[round(la, 6), round(lo, 6)]
                                                    for la, lo in ways[w][1]]]
                                   for w in ids]] for t, ids in found.items()})


def _load_service_tiles(tiles) -> set:
    """Put the stored ones of these tiles in the cache; returns which those were."""
    got = _stored_tiles("svc", tiles)
    try:
        _keep_service_tiles({t: {w: (hw, tuple(tuple(p) for p in geom))
                                 for w, hw, geom in row[1]} for t, row in got.items()})
    except (ValueError, TypeError, IndexError):
        return set()
    return set(got)


def _keep_service_tiles(found: dict):
    """Cache {tile: {way id: (highway, geometry)}}."""
    now = time.monotonic()
    with _service_lock:
        for t, ways in found.items():
            _service_ways.update(ways)
            _service_tiles[t] = (now, frozenset(ways))
        if len(_service_tiles) > SERVICE_TILE_MAX:       # forget the oldest half
            keep = sorted(_service_tiles.items(), key=lambda kv: kv[1][0])
            for t, _ in keep[:len(keep) // 2]:
                del _service_tiles[t]
            live = set().union(*(ids for _, ids in _service_tiles.values()))
            for wid in [w for w in _service_ways if w not in live]:
                del _service_ways[wid]


def clear_service_cache():
    with _service_lock:
        _service_tiles.clear()
        _service_ways.clear()


def service_roads_for(cands, deadline_s=20) -> ServiceRoads:
    """A ServiceRoads index covering these candidates' unnamed stretches, from the
    tile cache, fetching only the tiles it lacks (a few reads at most)."""
    tiles = _tiles_for_runs(unnamed_runs(cands))
    now = time.monotonic()
    with _service_lock:
        missing = sorted(t for t in tiles if t not in _service_tiles
                         or now - _service_tiles[t][0] > SERVICE_TILE_TTL_S)
    stored = _load_service_tiles(missing)
    missing = [t for t in missing if t not in stored]
    for k in range(0, len(missing), SERVICE_TILES_PER_QUERY):
        _in_halves(_fetch_service_tiles, missing[k:k + SERVICE_TILES_PER_QUERY], deadline_s)
    with _service_lock:
        ids = set().union(*(_service_tiles[t][1] for t in tiles if t in _service_tiles))
        ways = [_service_ways[w] for w in ids if w in _service_ways]
    return ServiceRoads().add_ways(ways)


# --------------------------------------------------------------------------- #
# What interrupts an effort: stop signs, lights, rail crossings, rough or unpaved road.
# Only a workout plan reads this, and only for the ~1 km tiles its straight stretches
# pass through. OSM is patchy here (many rural stop signs aren't mapped), so an empty
# answer means "none mapped", never "none there".
# --------------------------------------------------------------------------- #
HAZARD_MATCH_M = 6.0          # on the line ridden: a side road's own stop sign is further
HAZARD_SAME_KM = 0.05         # both sides of one junction count once
ROUGH_SMOOTHNESS = ("bad", "very_bad", "horrible", "very_horrible", "impassable")
HAZARD_MAX_TILES = 2 * SERVICE_TILES_PER_QUERY       # two reads at most per plan
_hazard_tiles: dict = {}      # tile -> (stored_at, points, rough segments)
_hazard_lock = threading.Lock()


def clear_hazard_cache():
    with _hazard_lock:
        _hazard_tiles.clear()


def _hazard_kind(tags: dict) -> str | None:
    if tags.get("railway") == "level_crossing":
        return "rail crossing"
    if tags.get("highway") == "traffic_signals":
        return "traffic light"
    # stop=minor on a junction means only the side roads stop
    if tags.get("highway") == "stop" and tags.get("stop") != "minor":
        return "stop sign"
    return None


def _is_rough(tags: dict) -> bool:
    return ((tags.get("surface") or "") in UNPAVED_SURFACES
            or (tags.get("smoothness") or "") in ROUGH_SMOOTHNESS)


def _strips(tiles) -> list:
    """Tiles merged into boxes (i0, j0, i1, j1), runs along whichever way leaves fewer:
    a 10 km straight is one box in the query instead of ten."""
    def along(axis):
        out = []
        for t in sorted(tiles, key=lambda t: (t[axis], t[1 - axis])):
            if out and out[-1][-1][axis] == t[axis] and out[-1][-1][1 - axis] + 1 == t[1 - axis]:
                out[-1].append(t)
            else:
                out.append([t])
        return [(*run[0], *run[-1]) for run in out]
    return min(along(0), along(1), key=len)


def _fetch_hazard_tiles(tiles, deadline_s):
    d = SERVICE_TILE_DEG
    hw = "|".join(ROAD_HIGHWAYS)
    rough = "|".join(ROUGH_SMOOTHNESS)
    dirt = "|".join(sorted(UNPAVED_SURFACES))
    parts = []
    for i0, j0, i1, j1 in _strips(tiles):
        bb = f"({i0 * d:.2f},{j0 * d:.2f},{(i1 + 1) * d:.2f},{(j1 + 1) * d:.2f})"
        parts.append(f'node["highway"~"^(stop|traffic_signals)$"]{bb};'
                     f'node["railway"="level_crossing"]{bb};'
                     f'way["highway"~"^({hw})$"]["surface"~"^({dirt})$"]{bb};'
                     f'way["highway"~"^({hw})$"]["smoothness"~"^({rough})$"]{bb};')
    query = (f"[out:json][timeout:{SERVICE_QUERY_S}][maxsize:{FAST_MAXSIZE}];("
             + "".join(parts) + ");out tags geom;")
    found = {t: ([], []) for t in tiles}
    for el in overpass_json(query, SERVICE_QUERY_S, deadline_s=deadline_s,
                            hedge_s=FAST_HEDGE_S):
        tags = el.get("tags", {})
        if el.get("type") == "node" or "lat" in el:
            kind = _hazard_kind(tags)
            t = (int(el["lat"] // d), int(el["lon"] // d))
            if kind and t in found:
                found[t][0].append((el["lat"], el["lon"], kind))
        elif _is_rough(tags):
            geom = [(g["lat"], g["lon"]) for g in el.get("geometry") or [] if g]
            for a, b in zip(geom, geom[1:]):
                for t in _cells_along(a, b, d):
                    if t in found:
                        found[t][1].append((a, b))
    now = time.time()
    _keep_hazard_tiles({t: (now, *row) for t, row in found.items()})
    _store_tiles("haz", {t: [int(now), points,
                             [[[round(v, 6) for v in a], [round(v, 6) for v in b]]
                              for a, b in segs]] for t, (points, segs) in found.items()})


def _load_hazard_tiles(tiles) -> set:
    """Put the stored ones of these tiles in the cache; returns which those were."""
    got = _stored_tiles("haz", tiles)
    try:
        # as fresh as now for the memory cache: the store has its own age limit
        _keep_hazard_tiles({t: (time.time(), [tuple(p) for p in row[1]],
                                [(tuple(a), tuple(b)) for a, b in row[2]])
                            for t, row in got.items()})
    except (ValueError, TypeError, IndexError):
        return set()
    return set(got)


def _keep_hazard_tiles(found: dict):
    with _hazard_lock:
        _hazard_tiles.update(found)
        while len(_hazard_tiles) > SERVICE_TILE_MAX:
            del _hazard_tiles[min(_hazard_tiles, key=lambda k: _hazard_tiles[k][0])]


class Hazards:
    """What `hazards_for` read, over the tiles it covers."""

    def __init__(self, tiles: dict):
        self.tiles = tiles            # tile -> (points, rough segments)

    def covers(self, p) -> bool:
        return (int(p[0] // SERVICE_TILE_DEG), int(p[1] // SERVICE_TILE_DEG)) in self.tiles

    def _near(self, a, b, which):
        pad = SERVICE_MATCH_M / 111_000.0
        cells = set()
        for dla in (-pad, pad):
            for dlo in (-pad, pad):
                cells |= _cells_along((a[0] + dla, a[1] + dlo), (b[0] + dla, b[1] + dlo),
                                      SERVICE_TILE_DEG)
        for t in cells:
            yield from self.tiles.get(t, ((), ()))[which]

    def on(self, a, b) -> set:
        """{(lat, lng, kind)} sitting on the stretch a-b."""
        return {q for q in self._near(a, b, 0)
                if _pt_seg_dist_m(q[:2], a, b) <= HAZARD_MATCH_M}

    def rough(self, a, b) -> bool:
        """True when the stretch a-b runs along an unpaved or rough road (both ends on
        it, so crossing one doesn't count)."""
        return any(_pt_seg_dist_m(mid, s, e) <= SERVICE_MATCH_M
                   and abs(math.cos(math.radians(_bearing(a, b) - _bearing(s, e)))) > 0.9
                   for mid in (((a[0] + b[0]) / 2, (a[1] + b[1]) / 2),)
                   for s, e in self._near(a, b, 1))


def hazards_for(runs, deadline_s=15) -> Hazards:
    """Hazards along these point lists (most wanted first; past HAZARD_MAX_TILES the rest
    stay uncovered = unknown), from the tile cache or at most two Overpass reads."""
    tiles: dict = {}
    for run in runs:
        for t in _tiles_for_runs([run]):
            if len(tiles) < HAZARD_MAX_TILES:
                tiles.setdefault(t)
    now = time.time()
    with _hazard_lock:
        missing = [t for t in tiles if t not in _hazard_tiles
                   or now - _hazard_tiles[t][0] > SERVICE_TILE_TTL_S]
    stored = _load_hazard_tiles(missing)
    missing = [t for t in missing if t not in stored]
    for k in range(0, len(missing), SERVICE_TILES_PER_QUERY):
        _in_halves(_fetch_hazard_tiles, missing[k:k + SERVICE_TILES_PER_QUERY], deadline_s)
    with _hazard_lock:
        return Hazards({t: _hazard_tiles[t][1:] for t in tiles if t in _hazard_tiles})


@dataclass
class RoadChecks:
    """What's known about a route's roads beyond the router's own classes."""
    fast: FastRoads | None = None     # speed limits / numbered routes
    hazards: Hazards | None = None    # stops, lights, rail crossings, rough road
    paved: bool = False               # the whole route is known to be paved


# Speed limits are read and kept in tiles, one small query each. Until 2026-12-22 a plan's
# whole area was one query: around Mokena that needed more than the 32 MB it declares
# (FAST_MAXSIZE), so it could never load there, and one failure lost everything. Now a try
# only asks for the tiles still missing, and a tile that's too big is read in quarters.
FAST_TILE_DEG = 0.2
FAST_TILE_DEADLINE_S = 20
FAST_SPLITS = 2                               # quarters of quarters at most
FAST_GIVE_UP = 2                              # this many failures and nothing read: an outage
FAST_CACHE_TTL_S = 24 * 3600
FAST_TILE_MAX = 300
FAST_CACHE_MAX = 16
STORED_MAP_S = 14 * 24 * 3600                 # road data changes slowly
_fast_tiles: dict = {}                        # tile -> (read at, [(geom, keys, RoadKind)])
_fast_parts: dict = {}                        # box -> ways: quarters of a tile not all in yet
_fast_big: set = set()                        # boxes that were too much for one query
_fast_cache: list = []                        # [(made at, FastRoads)], newest last
_fast_inflight: dict = {}                     # tile -> Future of a read running now
_fast_lock = threading.Lock()
# two at a time: what overpass-api.de allows one address
_fast_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)


def clear_fast_cache():
    with _fast_lock:
        _fast_tiles.clear()
        _fast_parts.clear()
        _fast_big.clear()
        _fast_cache.clear()
        _fast_inflight.clear()


def _fast_tiles_on(coords_lists) -> set:
    """The tiles these lines pass through."""
    out = set()
    for coords in coords_lists:
        if len(coords) == 1:
            out |= _cells_along(coords[0], coords[0], FAST_TILE_DEG)
        for a, b in zip(coords, coords[1:]):
            out |= _cells_along(a, b, FAST_TILE_DEG)
    return out


def _split_fast_ways(s, w, n, e, splits=FAST_SPLITS) -> list:
    """The ways in a box, read in quarters when that's too much for one query. Each read has
    its own FAST_TILE_DEADLINE_S, and quarters that were read are kept until the whole tile
    is in: on a slow day the four don't all make it in one try."""
    box = (s, w, n, e)
    with _fast_lock:
        if box in _fast_parts:
            return _fast_parts[box]
        big = box in _fast_big
    if not big:
        try:
            ways = FastRoads().build_bbox(*box, deadline_s=FAST_TILE_DEADLINE_S)._ways
            if splits < FAST_SPLITS:              # a quarter; whole tiles have their own cache
                with _fast_lock:
                    _fast_parts[box] = ways
            return ways
        except OverpassTooBig:
            if splits <= 0:
                raise
        with _fast_lock:
            _fast_big.add(box)                    # don't ask for it whole again
        log.info("speed limits: a %.2f deg box is too big for one query; reading quarters",
                 n - s)
    mid_la, mid_lo = round((s + n) / 2, 4), round((w + e) / 2, 4)
    parts = ((s, w, mid_la, mid_lo), (s, mid_lo, mid_la, e),
             (mid_la, w, n, mid_lo), (mid_la, mid_lo, n, e))
    out = [way for part in parts for way in _split_fast_ways(*part, splits - 1)]
    with _fast_lock:
        for part in parts:
            _fast_parts.pop(part, None)
        if splits < FAST_SPLITS:
            _fast_parts[box] = out
    return out


def _fast_key(t):
    return f"fast2:{t[0]},{t[1]}"


def _read_fast_tile(t):
    """One tile from Overpass, into the cache and the store."""
    d = FAST_TILE_DEG
    s, w, n, e = (round(v * d, 4) for v in (t[0], t[1], t[0] + 1, t[1] + 1))
    ways = _split_fast_ways(s, w, n, e)
    _keep_fast_tiles({t: ways})
    store.put_later({_fast_key(t): [int(time.time()), [
        [[[round(la, 6), round(lo, 6)] for la, lo in geom], sorted(keys), list(info)]
        for geom, keys, info in ways]]}, STORED_MAP_S)


def _keep_fast_tiles(found: dict):
    now = time.monotonic()
    with _fast_lock:
        for t, ways in found.items():
            _fast_tiles.pop(t, None)
            _fast_tiles[t] = (now, ways)
        while len(_fast_tiles) > FAST_TILE_MAX:
            del _fast_tiles[next(iter(_fast_tiles))]


def _load_fast_tiles(tiles):
    """Put the stored ones of these tiles in the cache."""
    rows = store.get_many([_fast_key(t) for t in tiles]) if tiles else {}
    for t in tiles:
        try:
            at, ways = rows[_fast_key(t)]
            if time.time() - at < STORED_MAP_S:
                _keep_fast_tiles({t: [([tuple(p) for p in geom], set(keys), RoadKind(*info))
                                      for geom, keys, info in ways]})
        except (KeyError, ValueError, TypeError, IndexError):
            continue                          # not stored, or unreadable: read it again


def _missing_fast_tiles(tiles) -> list:
    now = time.monotonic()
    with _fast_lock:
        return sorted(t for t in tiles if t not in _fast_tiles
                      or now - _fast_tiles[t][0] > FAST_CACHE_TTL_S)


def _submit_fast_tile(t):
    """(the running read of a tile, or a new one; whether it's new)"""
    with _fast_lock:
        fut = _fast_inflight.get(t)
        if fut is not None and not fut.cancelled():
            return fut, False
        fut = _fast_inflight[t] = _fast_pool.submit(_read_fast_tile, t)

    def gone(f):
        with _fast_lock:
            if _fast_inflight.get(t) is f:
                del _fast_inflight[t]
    fut.add_done_callback(gone)
    return fut, True


def _fast_from_tiles(tiles, deadline_s) -> FastRoads:
    """A FastRoads index of these tiles, reading those that aren't cached. Tiles that were
    read stay cached when others fail, so the next try only asks for the rest.
    `deadline_s` 0: only what's in memory."""
    tiles = frozenset(tiles)
    now = time.monotonic()
    with _fast_lock:
        _fast_cache[:] = [(t, src) for t, src in _fast_cache if now - t < FAST_CACHE_TTL_S]
        for _, src in reversed(_fast_cache):
            if tiles <= src.tiles:
                return src
    missing = _missing_fast_tiles(tiles)
    if missing and deadline_s > 0:
        _load_fast_tiles(missing)
        missing = _missing_fast_tiles(missing)
        jobs = {}
        for t in missing:
            fut, new = _submit_fast_tile(t)
            jobs[fut] = new
        left, last, failed, read = set(jobs), None, 0, 0
        while left and not (failed >= FAST_GIVE_UP and not read):
            done, left = concurrent.futures.wait(
                left, timeout=max(0.0, now + deadline_s - time.monotonic()),
                return_when=concurrent.futures.FIRST_COMPLETED)
            if not done:
                last = last or requests.Timeout("Overpass didn't answer before the deadline")
                break
            for fut in done:
                exc = None if fut.cancelled() else fut.exception()
                if exc is None and not fut.cancelled():
                    read += 1
                else:
                    failed, last = failed + 1, exc or last
        for fut in left:
            if jobs[fut]:
                fut.cancel()                  # not started yet: leave it for the next try
        missing = _missing_fast_tiles(tiles)
        if missing:
            why = f"{type(last).__name__}: {last}" if last is not None else "stopped"
            raise RuntimeError(f"{len(missing)} of {len(tiles)} map tiles not read; {why}")
    if missing:
        raise RuntimeError(f"{len(missing)} of {len(tiles)} map tiles not read yet")
    src, seen = FastRoads(), set()
    src.tiles = tiles
    with _fast_lock:
        rows = [w for t in sorted(tiles) if t in _fast_tiles for w in _fast_tiles[t][1]]
    for geom, keys, info in rows:             # a road on a tile edge is in both
        same = (tuple(geom), frozenset(keys))
        if same not in seen:
            seen.add(same)
            src.add_way(geom, keys, info)
    src._ways = []
    with _fast_lock:
        _fast_cache.append((time.monotonic(), src))
        del _fast_cache[:-FAST_CACHE_MAX]
    return src


def cached_fast_roads(s, w, n, e, deadline_s=60) -> FastRoads:
    """A FastRoads index covering the box, from the cache, the store or Overpass."""
    d = FAST_TILE_DEG
    return _fast_from_tiles([(i, j) for i in range(int(s // d), int(n // d) + 1)
                             for j in range(int(w // d), int(e // d) + 1)], deadline_s)


def fast_roads_for(coords_lists, deadline_s=60) -> FastRoads:
    """The same for just the tiles these routes pass through (fewer than their box)."""
    return _fast_from_tiles(_fast_tiles_on(coords_lists), deadline_s)


def fast_roads_near(lat, lng, reach_km, deadline_s=60) -> FastRoads:
    """Fast-road index for everywhere a ride of this reach from (lat, lng) can go."""
    dlat = reach_km / 111.32
    dlng = reach_km / (111.32 * max(0.2, math.cos(math.radians(lat))))
    return cached_fast_roads(lat - dlat, lng - dlng, lat + dlat, lng + dlng, deadline_s)


# --------------------------------------------------------------------------- #
# Surface-provider registry (work-plan Task 5)
# --------------------------------------------------------------------------- #
# OSM `surface=*` via `OverpassSurface` is the UNIVERSAL baseline (it runs
# everywhere). Region-specific data — a state DOT surface layer, a county
# road-commission GIS, or AADT traffic counts (work-plan Task 4b) — are OPTIONAL
# providers discovered by admin boundary: a provider's `applies_to(lat, lng)`
# gates it to its region, so adding/removing one changes only that region's reads.
# The default registry is EMPTY (only the OSM baseline runs); real regional
# providers (e.g. Indiana DOT LRSE_Surface_Type) plug in here without touching the
# pipeline. A provider mutates candidate surface fields where it has data and
# returns a short status note (or None).
class SurfaceProvider:
    """Base class for an optional regional surface-data provider.

    Subclass and implement `applies_to` (the admin-boundary gate) and `refine`
    (augment/override candidate surface fields where this source has data). Keep
    refinements ADDITIVE over the OSM baseline so a missing provider just means
    falling back to OSM — never a worse route.
    """
    name = "regional-surface"

    def applies_to(self, lat, lng) -> bool:
        return False

    def refine(self, cands):
        """Mutate candidate surface fields in place; return a note str or None."""
        return None


# Register regional providers here (none shipped by default — the mechanism is the
# deliverable; concrete state/DOT providers are future work, see PROJECT_CONTEXT).
REGIONAL_SURFACE_PROVIDERS: list = []


def regional_providers_for(lat, lng):
    """The registered regional providers whose admin boundary covers (lat, lng)."""
    return [p for p in REGIONAL_SURFACE_PROVIDERS if p.applies_to(lat, lng)]
