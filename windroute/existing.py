"""Routes that already exist: read a GPX / TCX file or a Ride with GPS route into a
`Candidate`, so `planner.fit_route` can ride it through the forecast and place a
workout on it without re-routing anything.

A routed candidate carries road names from the router. Here they come from the cue
sheet; a file without one gets a break at every real corner instead, so an effort is
never placed straight through a turn. `Candidate.names_known` says which it was.
"""
from __future__ import annotations

import copy
import math
import re
import xml.etree.ElementTree as ET

from .club import _cue_road
from .cues import LOOK_M, UNNAMED
from .geometry import _bearing, _haversine_km, _polyline_km
from .models import Candidate
from .routing import MAX_RIDE_KM, RoadName, _reversed_names, _smoothed_ascent

MAX_FILE_BYTES = 5_000_000
MAX_GAP_KM = 0.1              # sparse tracks (Ride with GPS keeps ~1 point per bend) are
                              # filled in to this, so wind and exposure are read all along
CORNER_DEG = 50.0             # a bend this sharp breaks an effort (cues: not "slight")
CUE_MATCH_KM = 0.05
LOOP_KM = 1.0                 # start and finish this close: it can be ridden either way

_TURN_TEXT = re.compile(r"^(turn|continue|keep|bear|slight|sharp|left|right|straight|"
                        r"make|u-?turn|[lr])\b", re.I)
_ROUTE_URL = re.compile(r"(?:^|//|\.)ridewithgps\.com/routes/(\d+)", re.I)


def route_id(text) -> int:
    """The id in a Ride with GPS route link (or a bare id). ValueError otherwise.
    Only the number is used: a link is never fetched as given."""
    s = str(text or "").strip()
    m = _ROUTE_URL.search(s)
    if m:
        return int(m.group(1))
    if re.fullmatch(r"\d{1,12}", s):
        return int(s)
    if "ridewithgps.com/trips" in s:
        raise ValueError("That's a recorded ride (a trip), not a route. Send a route link, "
                         "or the ride's GPX/TCX file.")
    raise ValueError("rwgps_url must be a Ride with GPS route link "
                     "(https://ridewithgps.com/routes/12345) or its number.")


def _is_turn(kind, text) -> bool:
    """A cue about where to go, not a point of interest or a workout's own marker."""
    return ("left" in kind.lower() or "right" in kind.lower()
            or bool(_TURN_TEXT.match(text.strip())))


def _names_from_cues(n, cues) -> list:
    """Road name for the stretch leaving each of n points. `cues`: [(point index, type,
    text)] in riding order. A turn that names no road still starts its own stretch."""
    names = [UNNAMED + "0"] * n
    for k, (i, kind, text) in enumerate(cues):
        if not _is_turn(kind, text):
            continue
        road = _cue_road(text) or f"{UNNAMED}{k + 1}"
        names[i:] = [road] * (n - i)
    return names


def _names_from_corners(coords) -> list:
    """No cue sheet: a new unnamed stretch at every sharp corner."""
    n = len(coords)
    cum = [0.0]
    for a, b in zip(coords, coords[1:]):
        cum.append(cum[-1] + _haversine_km(a, b))
    look = LOOK_M / 1000.0
    bends = []
    lo = hi = 0
    for i in range(1, n - 1):
        while lo < i - 1 and cum[i] - cum[lo + 1] >= look:
            lo += 1
        hi = max(hi, i + 1)
        while hi < n - 1 and cum[hi] - cum[i] < look:
            hi += 1
        turn = (_bearing(coords[i], coords[hi]) - _bearing(coords[lo], coords[i])
                + 540.0) % 360.0 - 180.0
        if abs(turn) >= CORNER_DEG:
            if bends and cum[i] - cum[bends[-1][0]] < 2 * look:
                if abs(turn) > bends[-1][1]:          # the same corner, nearer its apex
                    bends[-1] = (i, abs(turn))
            else:
                bends.append((i, abs(turn)))
    names = [UNNAMED + "0"] * n
    for k, (i, _) in enumerate(bends):
        names[i:] = [f"{UNNAMED}{k + 1}"] * (n - i)
    return names


def _fill_in(coords, eles, names):
    """The same line with no gap over MAX_GAP_KM (names / elevations carried along)."""
    out, oe, on = [coords[0]], ([eles[0]] if eles else None), []
    for k, (a, b) in enumerate(zip(coords, coords[1:])):
        m = max(1, math.ceil(_haversine_km(a, b) / MAX_GAP_KM))
        for s in range(1, m + 1):
            f = s / m
            out.append(b if s == m else (a[0] + f * (b[0] - a[0]), a[1] + f * (b[1] - a[1])))
            on.append(names[k])
            if oe is not None:
                oe.append(eles[k] + f * (eles[k + 1] - eles[k]))
    on.append(names[-1])
    return out, oe, on


def candidate(coords, eles=None, cues=(), name="", unpaved_frac=None) -> Candidate:
    """A `Candidate` for a finished line. `cues`: [(point index, type, text)]."""
    if len(coords) < 2:
        raise ValueError("That route has no track points.")
    if any(not (-90 <= la <= 90 and -180 <= lo <= 180) for la, lo in coords):
        raise ValueError("That route has points that aren't on the map.")
    km = _polyline_km(coords)
    if not 1.0 <= km <= MAX_RIDE_KM:
        raise ValueError(f"That route is {km:.1f} km; routes from 1 to {MAX_RIDE_KM:.0f} km "
                         f"can be fitted.")
    eles = eles if eles and len(eles) == len(coords) else None
    named = any(_is_turn(kind, text) and _cue_road(text) for _, kind, text in cues)
    if any(_is_turn(kind, text) for _, kind, text in cues):
        names = _names_from_cues(len(coords), cues)
        coords, eles, names = _fill_in(coords, eles, names)
    else:
        coords, eles, _ = _fill_in(coords, eles, [""] * len(coords))
        names = _names_from_corners(coords)
    u = unpaved_frac
    c = Candidate(coords=coords, distance_km=km,
                  ascent_m=_smoothed_ascent(eles) if eles else 0.0,
                  paved_frac=1.0 - (u or 0.0), unpaved_frac=u or 0.0, shape="route",
                  eles=eles, road_names=names, label=(name or "Your route").strip()[:80])
    c.names_known = named
    return c


def from_rwgps(data: dict) -> Candidate:
    """From a Ride with GPS route's JSON (`rwgps.get_route`)."""
    pts = [p for p in data.get("track_points") or []
           if p.get("x") is not None and p.get("y") is not None]
    coords = [(float(p["y"]), float(p["x"])) for p in pts]
    eles = [float(p["e"]) for p in pts] if all(p.get("e") is not None for p in pts) else None
    dist = [float(p.get("d") or 0.0) for p in pts]
    cues = []
    for q in data.get("course_points") or []:
        i = q.get("i")
        if not isinstance(i, int) or not 0 <= i < len(pts):
            if q.get("d") is None or not pts:
                continue
            i = min(range(len(pts)), key=lambda k: abs(dist[k] - float(q["d"])))
        cues.append((i, str(q.get("t") or ""), str(q.get("n") or "")))
    cues.sort(key=lambda q: q[0])
    pct = data.get("unpaved_pct")
    return candidate(coords, eles, cues, data.get("name") or "",
                     unpaved_frac=pct / 100.0 if isinstance(pct, (int, float)) else None)


def from_file_text(text: str) -> Candidate:
    """From the text of a GPX or TCX file."""
    if len(text.encode("utf-8", "replace")) > MAX_FILE_BYTES:
        raise ValueError("That file is too big (5 MB at most).")
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise ValueError("That isn't a plain GPX or TCX file.")
    try:
        root = ET.fromstring(text.strip().encode("utf-8"))
    except ET.ParseError as exc:
        raise ValueError(f"Couldn't read that as GPX or TCX ({exc}).") from None

    def tag(el):
        return el.tag.rsplit("}", 1)[-1]
    coords, eles, marks, name = [], [], [], ""
    try:
        for el in root.iter():
            t = tag(el)
            if t in ("trkpt", "rtept"):
                coords.append((float(el.attrib["lat"]), float(el.attrib["lon"])))
                eles.append(next((x.text for x in el if tag(x) == "ele"), None))
            elif t in ("Trackpoint", "CoursePoint"):
                v = {tag(x): x.text for x in el.iter()}
                if not v.get("LatitudeDegrees"):
                    continue
                p = (float(v["LatitudeDegrees"]), float(v["LongitudeDegrees"]))
                if t == "Trackpoint":
                    coords.append(p)
                    eles.append(v.get("AltitudeMeters"))
                else:
                    marks.append((p, v.get("PointType") or "",
                                  v.get("Notes") or v.get("Name") or ""))
            elif t in ("name", "Name") and not name and not coords:
                name = (el.text or "").strip()
        eles = [float(e) for e in eles] if all(e is not None for e in eles) else None
    except (KeyError, ValueError):
        raise ValueError("That file has a point without a valid position.") from None
    return candidate(coords, eles, _locate(coords, marks), name)


def _locate(coords, marks) -> list:
    """Course points -> [(point index, type, text)]. They're in riding order, so each is
    looked for onward from the last one: on a road ridden twice that finds the right pass."""
    out, j = [], 0
    for p, kind, text in marks:
        best = None
        for i in range(j, len(coords)):
            d = _haversine_km(coords[i], p)
            if best is not None and d > best[0] and best[0] <= CUE_MATCH_KM:
                break                                 # past the closest point of this pass
            if best is None or d < best[0]:
                best = (d, i)
        if best is not None and best[0] <= CUE_MATCH_KM:
            j = best[1]
            out.append((j, kind, text))
    return out


# What a stored route keeps: enough to ride it through a new forecast, draw it and make
# its files. Scores aren't kept; they're worked out again.
_KEPT = ("distance_km", "ascent_m", "paved_frac", "unpaved_frac", "shape", "busy_frac",
         "poor_road_frac", "fast_road_frac", "national_route_frac", "state_route_frac",
         "town_state_route_frac", "service_frac", "path_frac", "path_run_frac",
         "bikelane_frac", "busy_lane_frac", "sharrow_frac", "label", "name", "names_known")


def to_dict(c: Candidate) -> dict:
    """A route as plain JSON-able data (`from_dict` reads it back)."""
    d = {k: getattr(c, k) for k in _KEPT}
    d["coords"] = [[round(la, 6), round(lo, 6)] for la, lo in c.coords]
    d["eles"] = [round(e, 1) for e in c.eles] if c.eles else None
    if c.road_names:                       # [name, waytype, suit, paved] once per road
        roads, index = [], {}
        d["name_at"] = []
        for n in c.road_names:
            key = (str(n), getattr(n, "waytype", None), getattr(n, "suit", None),
                   getattr(n, "paved", None))
            if key not in index:
                index[key] = len(roads)
                roads.append(list(key))
            d["name_at"].append(index[key])
        d["roads"] = roads
    return d


def from_dict(d: dict) -> Candidate:
    roads = [RoadName(*r) for r in d.get("roads") or []]
    return Candidate(coords=[tuple(p) for p in d["coords"]], eles=d.get("eles"),
                     road_names=[roads[i] for i in d["name_at"]] if roads else None,
                     **{k: d[k] for k in _KEPT if k in d})


def copy_of(c: Candidate) -> Candidate:
    """A route from an earlier plan, to score again without touching that plan."""
    d = copy.copy(c)
    d.workout_fit, d.total_score, d.score_coords = None, 0.0, None
    return d


def reverse_of(c: Candidate):
    """(the route ridden the other way, "") or (None, why there's no point)."""
    if _haversine_km(c.coords[0], c.coords[-1]) > LOOP_KM:
        return None, "it starts and finishes in different places"
    step = max(1, len(c.coords) // 200)
    back = c.coords[::-1]
    gap = max(min(_haversine_km(p, q) for q in back[max(0, k - 40):k + 41])
              for k, p in list(enumerate(c.coords))[::step])
    if gap < 0.06:
        return None, "it's an out-and-back, the same both ways"
    r = copy_of(c)
    r.coords, r.eles = back, (c.eles[::-1] if c.eles else None)
    r.road_names = _reversed_names(c.road_names) if c.road_names else None
    r.ascent_m = _smoothed_ascent(r.eles) if r.eles else c.ascent_m
    return r, ""
