"""An optional cafe stop: find cafes along the routes (OSM) and, when the pick is a little
off the line, re-route that short stretch past it.

Only read when a plan asks for a stop. Opening hours are OSM's own text, passed on as
written; most cafes in small towns have none, and that is said, never guessed. When they
can be read (`hours.py`), a place that is closed or about to close on arrival isn't picked.
"""
from __future__ import annotations

import datetime as dt
import math
import threading
import time
from dataclasses import dataclass, replace

from . import hours, routing, store, surface
from .geometry import _haversine_km

ON_ROUTE_KM = 0.10            # this close to the line, you ride past the door
DETOUR_KM = 1.6               # furthest off the line worth re-routing for
REJOIN_KM = 0.8               # a detour leaves / rejoins this far either side
MAX_ADDED_KM = 5.0            # a longer detour (a river, a one-way system) is refused
KEEP_FROM_ENDS_KM = 3.0       # a cafe next to the start isn't a stop on the way
OFF_LINE_COST = 3.0           # 1 km off the line counts like 3 km from the mile asked for
NEAR_LINE_KM = 0.3            # further off than this costs FAR_COST on top
FAR_COST = 3.0
UNKNOWN_COST = 3.0            # ... and so do hours that aren't mapped or can't be read
PLAIN_COST = 6.0              # ... and a cafe nothing says is a coffee shop or bakery
COFFEE_WORDS = ("coffee", "espresso", "bakery", "bakehouse", "roaster", "donut", "doughnut",
                "pastry", "patisserie", "bagel")
MIN_OPEN_MIN = 30             # a stop needs this long before closing time
BEST_PART = (0.45, 0.75)      # with no mile asked for: this far round is ideal ...
OK_PART = (0.30, 0.85)        # ... and outside this isn't a stop on the way at all
AFTER_EFFORT_PART = 0.25      # after a late last effort: within this much more of the ride
VISIT_WINDING = 1.3           # roads to a cafe off the line, next to the crow-flies way
CACHE_S = 7 * 86400.0
_cache: dict = {}             # (s, w, n, e) -> (stored_at, [Cafe])
_lock = threading.Lock()


@dataclass(frozen=True)
class Cafe:
    name: str
    lat: float
    lng: float
    hours: str = ""           # OSM opening_hours, "" = not mapped
    coffee: bool = False      # a coffee shop or bakery by its tags or name (`is_coffee`)


@dataclass(frozen=True)
class Ask:
    after_last_effort: bool = True
    near_km: float | None = None


@dataclass(frozen=True)
class Stop:
    cafe: Cafe
    km: float                 # distance along the route
    off_km: float             # from the line to the cafe
    detour_km: float = 0.0    # distance the re-route added
    hours_in: float = 0.0     # riding time to get there
    visit_km: float = 0.0     # there-and-back distance when the route was left alone
    visit_measured: bool = False   # that came from the router (else estimated)
    rerouted: bool = False    # the route was changed to go to the door

    @property
    def on_route(self) -> bool:
        return self.off_km <= ON_ROUTE_KM

    @property
    def included(self) -> bool:
        """The route goes there: its distance and time cover getting to the cafe."""
        return self.on_route or self.rerouted


def parse_ask(spec) -> Ask | None:
    """{"after_last_effort": bool, "near_mi": number} -> Ask (None = no stop wanted)."""
    if spec is None:
        return None
    if not isinstance(spec, dict) or set(spec) - {"after_last_effort", "near_mi"}:
        raise ValueError("cafe_stop takes after_last_effort and near_mi.")
    near = spec.get("near_mi")
    if near is not None and not 0 < float(near) <= 155:
        raise ValueError("cafe_stop.near_mi must be between 0 and 155.")
    return Ask(bool(spec.get("after_last_effort", True)),
               None if near is None else float(near) * 1.609344)


def is_coffee(tags: dict) -> bool:
    """A coffee shop or bakery. "amenity=cafe" alone also covers lunch counters and
    meal-prep shops, so it takes a shop / cuisine tag or the name to say so."""
    kinds = {tags.get("shop") or ""} | {
        k.strip() for k in (tags.get("cuisine") or "").lower().split(";")}
    name = (tags.get("name") or "").lower()
    return bool(kinds & {"coffee", "coffee_shop", "bakery", "pastry", "cake", "donut",
                         "bagel"}) or any(w in name for w in COFFEE_WORDS)


def cafes_near(lat, lng, reach_km, deadline_s=12) -> list:
    """Named cafes in the box `reach_km` around a point: one Overpass read, cached."""
    dla = reach_km / 111.0
    dlo = dla / max(0.2, math.cos(math.radians(lat)))
    box = tuple(round(v, 1) for v in (lat - dla - .05, lng - dlo - .05,
                                      lat + dla + .05, lng + dlo + .05))
    with _lock:
        hit = _cache.get(box)
        if hit and time.time() - hit[0] < CACHE_S:
            return hit[1]
    key = "cafes2:" + ",".join(f"{v:.1f}" for v in box)
    kept = store.get(key)
    if isinstance(kept, list):
        out = [Cafe(*row) for row in kept]
        with _lock:
            _cache[box] = (time.time(), out)
        return out
    bb = "({:.1f},{:.1f},{:.1f},{:.1f})".format(*box)
    query = (f'[out:json][timeout:15];(nwr["amenity"="cafe"]["name"]{bb};'
             f'nwr["shop"~"^(coffee|bakery)$"]["name"]{bb};);out tags center;')
    found = {}
    for el in surface.overpass_json(query, 15, deadline_s=deadline_s, hedge_s=4):
        at = el if "lat" in el else el.get("center") or {}
        tags = el.get("tags", {})
        if "lat" in at and tags.get("name"):
            c = Cafe(tags["name"].strip()[:80], at["lat"], at["lon"],
                     (tags.get("opening_hours") or "").strip()[:200], is_coffee(tags))
            found[(c.name, round(c.lat, 3), round(c.lng, 3))] = c   # a node inside its building
    out = list(found.values())
    store.put_later({key: [[c.name, c.lat, c.lng, c.hours, c.coffee] for c in out]}, CACHE_S)
    with _lock:
        _cache[box] = (time.time(), out)
        while len(_cache) > 32:
            del _cache[min(_cache, key=lambda k: _cache[k][0])]
    return out


def _cum(coords) -> list:
    out = [0.0]
    for a, b in zip(coords, coords[1:]):
        out.append(out[-1] + _haversine_km(a, b))
    return out


def _passes(c, cafe, cum, lo, hi) -> list:
    """[(off_km, km along)] each time the route comes within DETOUR_KM of a cafe (an
    out-and-back passes twice): the closest point of each pass, where that lies between
    lo and hi km."""
    out, best = [], None
    for i in range(len(c.coords) - 1):
        a, b = c.coords[i], c.coords[i + 1]
        k = math.cos(math.radians(cafe.lat))
        ax, ay = (a[1] - cafe.lng) * k, a[0] - cafe.lat
        dx, dy = (b[1] - a[1]) * k, b[0] - a[0]
        n = dx * dx + dy * dy
        t = 0.0 if n == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / n))
        off = math.hypot(ax + t * dx, ay + t * dy) * 111.195
        km = cum[i] + t * (cum[i + 1] - cum[i])
        if off > DETOUR_KM or (best and km - best[1] > 2 * DETOUR_KM):
            if best:
                out.append(best)                 # gone past it
            best = None
        if off <= DETOUR_KM and (best is None or off < best[0]):
            best = (off, km)
    return [p for p in out + ([best] if best else []) if lo <= p[1] <= hi]


def earliest_km(c, ask: Ask) -> float:
    """Where a stop may start: past the start area and, when asked, the last effort."""
    fit = c.workout_fit
    done = max((p.end_km for p in fit.placements), default=0.0) if fit is not None else 0.0
    return max(KEEP_FROM_ENDS_KM, done if ask.after_last_effort else 0.0)


def too_late(cafe, at) -> bool:
    """Known to be closed `at` that time, or to close within MIN_OPEN_MIN of it."""
    end = hours.closes(cafe.hours, at)
    return end is False or (end is not None and end - at < dt.timedelta(minutes=MIN_OPEN_MIN))


def stops(c, cafes, ask: Ask, arrive=None) -> tuple:
    """([Stop], best first; why there is none). With `near_km` the stops nearest that come
    first; else those BEST_PART of the way round. Being on or beside the line comes next.
    `arrive(km)` -> the local time there: with it, a cafe whose mapped hours leave less
    than MIN_OPEN_MIN is dropped, and known hours are preferred to unknown ones."""
    cum = _cum(c.coords)
    total = cum[-1]
    lo, hi = earliest_km(c, ask), total - KEEP_FROM_ENDS_KM
    if ask.near_km is not None:
        ideal = (ask.near_km, ask.near_km)
    else:
        ideal = tuple(f * total for f in BEST_PART)
        ok = [f * total for f in OK_PART]
        if ask.after_last_effort and lo > ideal[0]:       # the workout ends late
            ideal = (lo, max(ideal[1], min(hi, lo + AFTER_EFFORT_PART * total)))
            ok[1] = max(ok[1], ideal[1])
        lo, hi = max(lo, ok[0]), min(hi, ok[1])
    found, shut, misplaced = [], [], []
    pad = DETOUR_KM / 111.0
    s, n = min(p[0] for p in c.coords) - pad, max(p[0] for p in c.coords) + pad
    for cafe in cafes:
        if not s <= cafe.lat <= n:
            continue
        for off, km in _passes(c, cafe, cum, 0.0, total):
            if not lo <= km <= hi:
                misplaced.append((off, km, cafe))
                continue
            cost = (max(ideal[0] - km, km - ideal[1], 0.0) + OFF_LINE_COST * off
                    + (FAR_COST if off > NEAR_LINE_KM else 0.0)
                    + (0.0 if cafe.coffee else PLAIN_COST))
            if arrive is not None:
                at = arrive(km + off * VISIT_WINDING)
                end = hours.closes(cafe.hours, at)
                if too_late(cafe, at):
                    shut.append((cost, cafe, at, end))
                    continue
                if end is None:
                    cost += UNKNOWN_COST
            found.append((cost, Stop(cafe, km, off)))
    found.sort(key=lambda f: f[0])
    if found:
        return [f[1] for f in found], ""
    if shut:
        _, cafe, at, end = min(shut, key=lambda f: f[0])
        return [], (f"{cafe.name} is closed when you'd get there ({at:%H:%M})" if end is False
                    else f"{cafe.name} closes at {end:%H:%M} and you'd get there at "
                         f"{at:%H:%M}")
    if misplaced:
        _, km, cafe = min(misplaced, key=lambda f: f[0])
        return [], (f"the closest, {cafe.name}, is {km / 1.609344:.1f} mi into a "
                    f"{total / 1.609344:.1f} mi ride: not a stop on the way"
                    + (" after the last effort" if km < earliest_km(c, ask)
                       and earliest_km(c, ask) > KEEP_FROM_ENDS_KM else ""))
    return [], "none is mapped on or near this route"


def best_stop(c, cafes, ask: Ask, arrive=None) -> Stop | None:
    """The first of `stops`."""
    found, _ = stops(c, cafes, ask, arrive)
    return found[0] if found else None


def unvisited(stop: Stop) -> Stop:
    """This stop on a route left alone, with an estimate of the way there and back."""
    if stop.on_route or stop.visit_km:
        return stop
    return replace(stop, visit_km=2.0 * stop.off_km * VISIT_WINDING)


def detour(c, stop: Stop, ask: Ask, api_key, ride_type, timeout=20):
    """(route re-routed past the cafe, its Stop), one routing call. (None, the stop with
    its there-and-back distance) when there's no room for a detour, no road goes near the
    door, or it adds more than MAX_ADDED_KM. `c` itself isn't changed."""
    cum = _cum(c.coords)
    lo = earliest_km(c, ask)
    i = next((k for k, km in enumerate(cum) if km >= max(lo, stop.km - REJOIN_KM)), None)
    j = next((k for k, km in enumerate(cum) if km >= stop.km + REJOIN_KM), len(cum) - 1)
    if i is None or cum[i] > stop.km + REJOIN_KM or j <= i:
        return None, unvisited(stop)
    profile = c.profile or routing.PROFILE_BY_RIDE.get(ride_type, "cycling-regular")
    a, b = c.coords[i], c.coords[j]
    leg = routing._ors_directions(api_key, profile, [
        [a[1], a[0]], [stop.cafe.lng, stop.cafe.lat], [b[1], b[0]]], timeout,
        keep_spurs=True)
    cut = cum[j] - cum[i]
    added = leg.dist_km - cut
    if len(leg.coords) < 2:
        return None, unvisited(stop)
    refused = replace(stop, visit_km=added, visit_measured=True) if (
        added >= 2 * stop.off_km) else unvisited(stop)
    if added > MAX_ADDED_KM:
        return None, refused
    total = c.distance_km + added
    keep = max(0.0, c.distance_km - cut)

    def mixed(old, new):                 # shares re-weighted by distance
        return (old * keep + new * leg.dist_km) / total
    eles = names = None
    if c.eles and leg.eles:
        eles = c.eles[:i] + list(leg.eles) + c.eles[j + 1:]
    if c.road_names and leg.names:
        # the leg's last name is only an end marker: the road on from b is the route's own
        names = c.road_names[:i] + list(leg.names[:-1]) + c.road_names[j:]
    out = replace(
        c, coords=c.coords[:i] + list(leg.coords) + c.coords[j + 1:], distance_km=total,
        eles=eles, road_names=names, waypoints=None,
        ascent_m=routing._smoothed_ascent(eles) if eles else c.ascent_m,
        paved_frac=mixed(c.paved_frac, leg.paved),
        unpaved_frac=mixed(c.unpaved_frac, leg.unpaved),
        busy_frac=mixed(c.busy_frac, leg.busy),
        poor_road_frac=mixed(c.poor_road_frac, leg.poor),
        path_frac=mixed(c.path_frac, leg.path),
        path_run_frac=max(c.path_run_frac * c.distance_km, leg.path_run_km) / total)
    new_cum = _cum(out.coords)
    hit = min(_passes(out, stop.cafe, new_cum, new_cum[i],
                      new_cum[i + len(leg.coords) - 1]), default=None)
    if hit is None or hit[0] > min(NEAR_LINE_KM, max(ON_ROUTE_KM, stop.off_km / 2.0)):
        return None, unvisited(stop)     # no road goes near the door
    return out, Stop(stop.cafe, hit[1], hit[0], detour_km=max(0.0, added), rerouted=True)
