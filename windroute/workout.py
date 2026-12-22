"""Workout-aware planning: fit a structured outdoor workout onto a route.

Give `plan_routes(workout=...)` a list of efforts (e.g. 2 x 12 min tempo, into the
headwind) and every candidate route is searched for **effort windows**: stretches
long enough to hold each effort at its speed, with no sharp turns, after the warm-up,
in order, with a minimum easy gap between them. Routes that fit every effort rank
above routes that don't (and say why), a better fit (a stronger headwind, say) ranks
higher, and the plan gets each effort's placement plus an Intervals.icu workout made
of **distance** steps that add up to the route, so the head unit's workout and the
course stay in step.

Pure: reads finished candidates + the wind, no network. The ride model is the
scorer's own (`scoring.ground_speed_mph`, the wind field met over time, exposure),
so placements agree with the wind line the route was ranked on.

Workout input (JSON-friendly)::

    {"efforts": [{"label": "Tempo 1", "duration_min": 12, "target_pct_ftp": [78, 83],
                  "prefer": "headwind", "cadence_rpm": 78}],
     "warmup_min": 15, "min_gap_min": 8, "ftp_w": 221}

`efforts: []` (a Z2 ride) changes nothing in the ranking; it still gets a workout text.
"""
from __future__ import annotations

import itertools
import math
import re
from dataclasses import dataclass, field, replace

from .cues import make_cues, shown
from .geometry import _bearing, _haversine_km, _polyline_km
from .models import Candidate, Wind
from .routing import BUSY_WAYTYPES, PATH_WAYTYPES, SUIT_POOR_MAX
from .scoring import _MPH_TO_KMH, _steady_field, ground_speed_mph
from .surface import HAZARD_SAME_KM

PREFERS = ("headwind", "any", "climb", "flat")
STEP_KM = 0.1                 # routes are re-sampled to this spacing for the search
ENDURANCE_PCT = 68.0          # the % of FTP the rider's average pace is ridden at
COOLDOWN_KM = 3.0             # the last stretch, ridden easy (`- Cooldown 3km 50%`)
END_BUFFER_KM = 1.0           # ... and an effort ends at least this far before it
HEADWIND_MIN_MPH = 0.5        # a "headwind" window needs at least this much (felt) ...
CALM_MPH = 3.0                # ... unless the day is calm (mean wind met below this)
STRONG_HEADWIND_FRAC = 0.4   # felt headwind / wind met below this = a weak headwind fit
MIN_STEP_KM = 1.0            # an Endurance step shorter than this merges into the warm-up
SHELTER_COST = 0.3            # town / woods (sheltered land) cost this per unit of fit
# Roads under an effort: what a window loses for what's on it (quality is -1..1), so a
# clean road wins unless it's the only one that fits.
STOP_COST = {"stop sign": 0.12, "traffic light": 0.15, "rail crossing": 0.2}
STOP_COST_MAX = 0.8
BUSY_COST = 0.5
ROUGH_COST = 0.8
NOT_ROAD_MAX_KM = 0.1         # path / unnamed way allowed inside a window (map noise)
END_FREE_KM = 0.05            # a stop right where the effort starts or ends is harmless
KNOWN_FRAC = 0.8              # share of an effort's road that must be checked to say "good"
ROAD_TIE = 0.02               # most a route can lose for the roads under its efforts
W_EFFORT = 0.6                # route-score bonus per unit of mean effort quality (-1..1)

# Step targets, matched to how the owner writes distance workouts in Intervals.icu.
WARMUP_PCT = (63, 70)
EASY_PCT = (60, 68)
HOME_PCT = (65, 72)
COOLDOWN_PCT = 50

_PREFER_WORD = {"headwind": "headwind", "any": "", "climb": "climbing", "flat": "flat"}
_COMPASS8 = ["north", "northeast", "east", "southeast", "south", "southwest", "west",
             "northwest"]


# --------------------------------------------------------------------------- #
# Input
# --------------------------------------------------------------------------- #
@dataclass
class Effort:
    label: str
    duration_min: float
    lo_pct: float
    hi_pct: float
    prefer: str = "headwind"
    cadence_rpm: int | None = None

    @property
    def mid_pct(self) -> float:
        return (self.lo_pct + self.hi_pct) / 2.0


@dataclass
class Workout:
    efforts: list
    warmup_min: float = 15.0
    min_gap_min: float = 8.0
    ftp_w: float | None = None


def parse_workout(d) -> Workout | None:
    """A `Workout` from the JSON shape above (None for None). Raises ValueError with a
    rider-readable message on bad input."""
    if d is None:
        return None
    if isinstance(d, Workout):
        return d
    if not isinstance(d, dict):
        raise ValueError("workout must be an object with an 'efforts' list")
    efforts = []
    for k, e in enumerate(d.get("efforts") or []):
        if not isinstance(e, dict):
            raise ValueError(f"effort {k + 1} must be an object")
        try:
            dur = float(e["duration_min"])
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"effort {k + 1} needs duration_min (minutes)") from None
        if not 1 <= dur <= 180:
            raise ValueError(f"effort {k + 1}: duration_min must be 1-180")
        pct = e.get("target_pct_ftp", [75, 85])
        if isinstance(pct, (int, float)):
            pct = [pct, pct]
        try:
            lo, hi = sorted(float(x) for x in pct)
        except (TypeError, ValueError):
            raise ValueError(f"effort {k + 1}: target_pct_ftp must be [lo, hi]") from None
        if not 30 <= lo <= hi <= 200:
            raise ValueError(f"effort {k + 1}: target_pct_ftp must be within 30-200")
        prefer = str(e.get("prefer") or "headwind").lower().strip()
        if prefer not in PREFERS:
            raise ValueError(f"effort {k + 1}: prefer must be one of {', '.join(PREFERS)}")
        cad = e.get("cadence_rpm")
        cad = int(cad) if cad not in (None, "") else None
        label = str(e.get("label") or f"Effort {k + 1}").strip()[:30] or f"Effort {k + 1}"
        efforts.append(Effort(label, dur, lo, hi, prefer, cad))
    ftp = d.get("ftp_w")
    return Workout(efforts=efforts,
                   warmup_min=max(0.0, float(d.get("warmup_min", 15) or 0)),
                   min_gap_min=max(0.0, float(d.get("min_gap_min", 8) or 0)),
                   ftp_w=float(ftp) if ftp not in (None, "") else None)


# --------------------------------------------------------------------------- #
# Route profile: the route re-sampled every ~100 m with what the search needs
# --------------------------------------------------------------------------- #
@dataclass
class Profile:
    pts: list                 # [(lat, lng)] re-sampled points
    km: list                  # cumulative km at each point
    t: list                   # ride clock (hours) at each point at the base pace
    hw: list                  # felt headwind (mph, + head) on the stretch leaving point i
    raw: list                 # forecast headwind (mph) on that stretch
    met: list                 # wind speed (mph) on that stretch
    shelter: list             # 0 (open) .. 1 (fully sheltered) on that stretch
    ele: list | None          # elevation (m) at each point, or None
    names: list               # road name leaving each point ("" unnamed)
    brg: list                 # bearing of the stretch leaving point i
    breaks: list              # sorted point indices where a sharp turn / u-turn is
    cues: list                # the route's cue sheet (make_cues on the ORIGINAL coords)
    speed_mph: float
    wind_known: bool
    not_road: list = None     # cumulative km on paths / unnamed ways, up to each point
    busy: list = None         # cumulative km on busy roads ...
    busy_known: list = None   # ... and where that could be told
    rough: list = None        # cumulative km unpaved or rough ...
    paved_known: list = None  # ... and known to be paved
    checked: list = None      # cumulative km covered by the stop / light / rail read
    stops: list = field(default_factory=list)     # [(km, kind)] in riding order
    windows: dict = field(default_factory=dict)   # `_windows` answers already worked out


def _sharp(cue) -> bool:
    """A cue that breaks an effort: a real turn or a u-turn. Slight bends and
    'Continue onto' (same line, new name) don't."""
    return cue["type"] in ("Left", "Right", "Generic") and "slight" not in cue["text"]


def route_profile(c: Candidate, wind: Wind, speed_mph: float) -> Profile:
    """Re-sample a route every STEP_KM and ride it at `speed_mph` through the wind
    (felt headwind, ground speed and clock exactly as `scoring._ride_segments`)."""
    coords = c.coords
    names_in = c.road_names if c.road_names and len(c.road_names) == len(coords) else None
    eles_in = c.eles if c.eles and len(c.eles) == len(coords) else None
    cue_list = make_cues(coords, names_in) if names_in else []

    pts, km, names, ele = [coords[0]], [0.0], [], ([eles_in[0]] if eles_in else None)
    for k, (a, b) in enumerate(zip(coords, coords[1:])):
        d = _haversine_km(a, b)
        n = max(1, math.ceil(d / STEP_KM)) if d > 0 else 0
        nm = names_in[k] if names_in else ""
        for s in range(1, n + 1):
            f = s / n
            pts.append((a[0] + f * (b[0] - a[0]), a[1] + f * (b[1] - a[1])))
            km.append(km[-1] + d / n)
            names.append(nm)
            if ele is not None:
                ele.append(eles_in[k] + f * (eles_in[k + 1] - eles_in[k]))
    names.append(names[-1] if names else "")

    # sharp-turn cues, located on the re-sampled points by distance along the route
    breaks = []
    for q in cue_list:
        if _sharp(q):
            j = min(range(len(km)), key=lambda i: abs(km[i] - q["km"]))
            breaks.append(j)
    breaks.sort()

    fld = None
    if wind is not None and wind.known:
        fld = wind.field if wind.field is not None else _steady_field(wind)
    expo = getattr(wind, "exposure", None) if wind is not None else None
    speed_mph = max(1.0, speed_mph)
    t, hw, raw, met, shelter, brg = [0.0], [], [], [], [], []
    for a, b in zip(pts, pts[1:]):
        d = _haversine_km(a, b)
        bb = _bearing(a, b)
        mid = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
        r = m = 0.0
        if fld is not None:
            u, v = fld.vector_at(mid[0], mid[1], t[-1] + d / 2 / (speed_mph * _MPH_TO_KMH))
            r = u * math.sin(math.radians(bb)) + v * math.cos(math.radians(bb))
            m = math.hypot(u, v)
        fac = expo.factor(mid[0], mid[1]) if expo is not None else 1.0
        hw.append(r * fac)
        raw.append(r)
        met.append(m)
        shelter.append(max(0.0, min(1.0, (1.0 - fac) / 0.4)))
        brg.append(bb)
        t.append(t[-1] + d / (ground_speed_mph(speed_mph, r * fac) * _MPH_TO_KMH))
    for arr in (hw, raw, met, shelter, brg):
        arr.append(arr[-1] if arr else 0.0)
    p = Profile(pts, km, t, hw, raw, met, shelter, ele, names, brg, breaks, cue_list,
                speed_mph, fld is not None)
    _read_roads(p, c)
    return p


# "Old Plank Road Trail": only for routes read from a file, where the router's own way
# type isn't there to say (plenty of suburban streets are called "... Trail").
_TRAIL = re.compile(r"\b(trail|greenway|bikeway|bike path|path|towpath)\b", re.I)


def _read_roads(p: Profile, c: Candidate):
    """Fill in the profile's running totals of what kind of road is underneath."""
    checks = getattr(c, "road_checks", None)
    fast = checks.fast if checks else None
    hazards = checks.hazards if checks else None
    named = c.names_known and any(shown(n) or getattr(n, "waytype", None) is not None
                                  for n in p.names)
    keys = ("not_road", "busy", "busy_known", "rough", "paved_known", "checked")
    run = {k: [0.0] for k in keys}
    seen: dict = {}
    for i, (a, b) in enumerate(zip(p.pts, p.pts[1:])):
        d, n = p.km[i + 1] - p.km[i], p.names[i]
        waytype, suit = getattr(n, "waytype", None), getattr(n, "suit", None)
        paved = getattr(n, "paved", None)
        if paved is None and checks and checks.paved:
            paved = True
        name = shown(n)
        off = named and (not name.strip() or waytype in PATH_WAYTYPES
                         or (waytype is None and bool(_TRAIL.search(name))))
        busy = waytype in BUSY_WAYTYPES or (suit is not None and suit <= SUIT_POOR_MAX)
        known = waytype is not None
        mid = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
        if fast is not None and name and fast.covers([mid]):
            road = fast.kind(mid, name)
            busy, known = busy or road.fast or bool(road.tier), True
        rough, covered = paved is False, hazards is not None and hazards.covers(mid)
        if covered:
            rough = rough or hazards.rough(a, b)
            for q in hazards.on(a, b):
                if q not in seen:
                    seen[q] = p.km[i]
        for k, hit in zip(keys, (off, busy, known, rough, paved is True and not rough,
                                 covered)):
            run[k].append(run[k][-1] + (d if hit else 0.0))
    for k in keys:
        setattr(p, k, run[k])
    last: dict = {}
    for (_, _, kind), km in sorted(seen.items(), key=lambda kv: kv[1]):
        if km - last.get(kind, -1.0) > HAZARD_SAME_KM * 2:     # one junction, one stop
            p.stops.append((km, kind))
        last[kind] = km


def _stops_in(p: Profile, i, j) -> list:
    lo, hi = p.km[i] + END_FREE_KM, p.km[j] - END_FREE_KM - STEP_KM
    return [kind for km, kind in p.stops if lo <= km <= hi]


def _road_cost(p: Profile, i, j) -> float:
    """What the road under a window takes off its quality (0 = nothing found)."""
    km = max(p.km[j] - p.km[i], 1e-6)
    stops = sum(STOP_COST[k] for k in _stops_in(p, i, j))
    return (min(stops, STOP_COST_MAX) + BUSY_COST * (p.busy[j] - p.busy[i]) / km
            + ROUGH_COST * (p.rough[j] - p.rough[i]) / km)


def road_quality(p: Profile, i, j) -> tuple:
    """('good' | 'ok' | 'poor' | 'unknown', short note) for the road under a window.
    'good' needs evidence: traffic, surface and stops all checked with nothing found."""
    km = max(p.km[j] - p.km[i], 1e-6)
    share = lambda arr: (arr[j] - arr[i]) / km
    busy, rough, kinds = share(p.busy), share(p.rough), _stops_in(p, i, j)
    said, poor = [], False
    if busy >= 0.05:
        said.append(f"busy road for {busy * 100:.0f}%")
        poor = poor or busy >= 0.25
    if rough >= 0.05:
        said.append(f"rough or unpaved for {rough * 100:.0f}%")
        poor = poor or rough >= 0.1
    for kind in STOP_COST:
        n = kinds.count(kind)
        if n:
            said.append(f"{n} {kind}{'s' if n > 1 else ''}")
    poor = poor or len(kinds) >= 3
    gaps = [word for word, arr in (("traffic", p.busy_known), ("surface", p.paved_known),
                                   ("stop signs and lights", p.checked))
            if share(arr) + (rough if word == "surface" else 0.0) < KNOWN_FRAC]
    if gaps:
        said.append(f"{', '.join(gaps)} not known")
    if poor:
        return "poor", "; ".join(said)
    if gaps:
        return "unknown", "; ".join(said)
    if said:
        return "ok", "; ".join(said)
    return "good", "quiet and paved, no stops mapped"


def rate_roads(c: Candidate, wind: Wind, speed_mph: float):
    """Rate the road under each placed effort again, after `c.road_checks` changed."""
    if c.workout_fit is None or not c.workout_fit.placements:
        return
    p = route_profile(c, wind, speed_mph)
    for pl in c.workout_fit.placements:
        pl.road_quality, pl.road_note = road_quality(p, pl.i0, pl.i1)


def effort_runs(c: Candidate, wind: Wind, workout: Workout, speed_mph: float) -> list:
    """The stretches of `c` some effort could be placed on, as point lists: what's worth
    checking for stops and rough road."""
    p = route_profile(c, wind, speed_mph)
    last_km = p.km[-1] - COOLDOWN_KM - END_BUFFER_KM
    spans = sorted((i, j) for e in workout.efforts
                   for i, j, _ in _windows(p, e, workout.warmup_min / 60.0, last_km))
    runs: list = []
    for i, j in spans:
        if runs and i <= runs[-1][1]:
            runs[-1][1] = max(runs[-1][1], j)
        else:
            runs.append([i, j])
    return [p.pts[i:j + 1] for i, j in runs]


def effort_speed_mph(base_mph: float, pct: float) -> float:
    """Still-air speed at `pct` of FTP when the base pace is ridden at ENDURANCE_PCT:
    aero power ~ v^3, so speed scales with the cube root of power."""
    return base_mph * (max(pct, 1.0) / ENDURANCE_PCT) ** (1.0 / 3.0)


def _effort_clock(p: Profile, mph: float) -> list:
    """Cumulative hours along the profile ridden at `mph` (still air) through the wind."""
    t = [0.0]
    for i in range(len(p.pts) - 1):
        d = p.km[i + 1] - p.km[i]
        t.append(t[-1] + d / (ground_speed_mph(mph, p.hw[i]) * _MPH_TO_KMH))
    return t


# --------------------------------------------------------------------------- #
# Window search
# --------------------------------------------------------------------------- #
@dataclass
class Placement:
    label: str
    start_km: float
    end_km: float
    start_min: float          # ride clock (efforts ridden at their speed)
    end_min: float
    road: str
    direction: str            # "south"
    headwind_mph: float       # mean forecast headwind (+) / tailwind (-) over the effort
    grade_pct: float          # mean grade over the effort
    until: str                # what ends it: "left onto CR 900N" / "the 14.2 km mark"
    i0: int = 0               # profile indices (internal)
    i1: int = 0
    lat: float = 0.0
    lng: float = 0.0
    end_lat: float = 0.0
    end_lng: float = 0.0
    road_quality: str = "unknown"     # good | ok | poor | unknown (`road_quality`)
    road_note: str = ""

    def to_dict(self):
        return {"label": self.label,
                "start_km": round(self.start_km, 2), "end_km": round(self.end_km, 2),
                "start_mi": round(self.start_km / 1.609344, 2),
                "end_mi": round(self.end_km / 1.609344, 2),
                "start_time": _mmss(self.start_min), "end_time": _mmss(self.end_min),
                "road": self.road or "unnamed road", "direction": self.direction,
                "headwind_mph": round(self.headwind_mph, 1),
                "grade_pct": round(self.grade_pct, 1), "until": self.until,
                "road_quality": self.road_quality, "road_note": self.road_note}


@dataclass
class WorkoutFit:
    fits: bool
    placements: list = field(default_factory=list)
    quality: float = 0.0      # mean preference match over the efforts, -1..1
    note: str = ""            # why it doesn't fit, or which efforts fit only weakly
    weak: list = field(default_factory=list)   # labels of efforts with a weak headwind
    road_cost: float = 0.0    # mean `_road_cost` of the windows; not in `quality`

    @property
    def strength(self) -> str:
        """'strong' | 'weak' | 'none' (for tools / cards)."""
        return "none" if not self.fits else ("weak" if self.weak else "strong")


def _mmss(minutes: float) -> str:
    m = int(round(minutes))
    return f"{m // 60}:{m % 60:02d}"


def _wmean(vals, km, i, j):
    tot = km[j] - km[i]
    if tot <= 0:
        return vals[i]
    return sum(vals[k] * (km[k + 1] - km[k]) for k in range(i, j)) / tot


def _grade(p: Profile, i, j) -> float:
    if p.ele is None or p.km[j] - p.km[i] <= 0:
        return 0.0
    return (p.ele[j] - p.ele[i]) / ((p.km[j] - p.km[i]) * 1000.0) * 100.0


def _abs_grade(p: Profile, i, j) -> float:
    if p.ele is None or p.km[j] - p.km[i] <= 0:
        return 0.0
    rise = sum(abs(p.ele[k + 1] - p.ele[k]) for k in range(i, j))
    return rise / ((p.km[j] - p.km[i]) * 1000.0) * 100.0


def _windows(p: Profile, e: Effort, warm_h: float, last_km: float):
    """Every valid window for effort `e`: [(i0, i1, quality)], ordered by start.
    A window starts at a profile point, runs until it has taken `duration_min` at the
    effort's speed, has no sharp turn strictly inside, starts after the warm-up and
    ends by `last_km`. `quality` scores the match to `e.prefer` (-1..1)."""
    key = (e.duration_min, e.mid_pct, e.prefer, warm_h, last_km)
    if key not in p.windows:
        p.windows[key] = _find_windows(p, e, warm_h, last_km)
    return p.windows[key]


def _find_windows(p: Profile, e: Effort, warm_h: float, last_km: float):
    te = _effort_clock(p, effort_speed_mph(p.speed_mph, e.mid_pct))
    dur = e.duration_min / 60.0
    n = len(p.pts)
    calm = not p.wind_known or (sum(p.met) / max(1, len(p.met))) < CALM_MPH
    out, j, b = [], 0, 0
    for i in range(n - 1):
        if p.t[i] < warm_h:
            continue
        j = max(j, i + 1)
        while j < n - 1 and te[j] - te[i] < dur:
            j += 1
        if te[j] - te[i] < dur or p.km[j] > last_km:
            break                                   # later starts only end later
        while b < len(p.breaks) and p.breaks[b] <= i:
            b += 1
        if b < len(p.breaks) and p.breaks[b] < j:
            continue                                # a sharp turn inside
        if p.not_road[j] - p.not_road[i] > NOT_ROAD_MAX_KM:
            continue                                # a path or a nameless way
        felt = _wmean(p.hw, p.km, i, j)
        if e.prefer == "headwind":
            if not calm and felt < HEADWIND_MIN_MPH:
                continue                            # not a headwind stretch
            met = max(_wmean(p.met, p.km, i, j), CALM_MPH)
            q = max(-1.0, min(1.0, felt / met))
        elif e.prefer == "climb":
            q = max(-1.0, min(1.0, _grade(p, i, j) / 3.0))
        elif e.prefer == "flat":
            q = 1.0 - min(1.0, _abs_grade(p, i, j) / 2.0)
        else:
            q = 0.0
        q -= SHELTER_COST * _wmean(p.shelter, p.km, i, j) + _road_cost(p, i, j)
        out.append((i, j, q))
    return out


def _compass8(deg: float) -> str:
    return _COMPASS8[int(((deg % 360) + 22.5) // 45) % 8]


UNTIL_TURN_KM = 0.2           # a turn this close to where the effort stops marks its end


def _until(p: Profile, j: int) -> str:
    """What ends the window at point j: the cue there ("right onto Mill Rd"), else the km
    mark, with the next turn as the one it comes before."""
    km = p.km[j]
    near = min(p.cues, key=lambda q: abs(q["km"] - km), default=None)
    if near is not None and abs(near["km"] - km) <= UNTIL_TURN_KM:
        text = near["text"].removeprefix("Turn ")
        return text[0].lower() + text[1:]
    mark = f"km {km:.1f}"
    q = next((q for q in p.cues if q["km"] > km), None)
    if q is None:
        return mark
    road = short_road(q["road"])
    if q["text"].startswith("Turn around"):
        return f"{mark}, before you turn around"
    if q["text"].startswith("Continue"):
        return f"{mark}, before {road}"
    return f"{mark}, before the turn" + (f" onto {road}" if road else "")


def fit_workout(c: Candidate, wind: Wind, workout: Workout, speed_mph: float,
                profile: Profile | None = None) -> WorkoutFit:
    """Place `workout`'s efforts on route `c` (best total match, in order, with the
    warm-up and gaps). Returns how well it fits; never raises on a bad route."""
    if not workout or not workout.efforts:
        return WorkoutFit(True)
    p = profile or route_profile(c, wind, speed_mph)
    total = p.km[-1]
    last_km = total - COOLDOWN_KM - END_BUFFER_KM
    warm_h = workout.warmup_min / 60.0
    gap_h = workout.min_gap_min / 60.0

    # DP over efforts: best[k][w] = best summed quality of efforts 0..k with effort k
    # in window w. A window of effort k-1 may precede w when it ends (+ gap) before w
    # starts; windows are ordered by start and their ends grow with it, so the allowed
    # predecessors are a prefix and a running max does it in one pass.
    layers, prev = [], None
    for k, e in enumerate(workout.efforts):
        ws = _windows(p, e, warm_h, last_km)
        best, back = [], []
        if prev is None:
            best = [q for _, _, q in ws]
            back = [-1] * len(ws)
        else:
            pws, pbest = prev
            ptr, run, arg = 0, -math.inf, -1
            for i0, i1, q in ws:
                while ptr < len(pws) and p.t[pws[ptr][1]] + gap_h <= p.t[i0]:
                    if pbest[ptr] > run:
                        run, arg = pbest[ptr], ptr
                    ptr += 1
                best.append(q + run if arg >= 0 else -math.inf)
                back.append(arg)
        ok = [w for w, s in enumerate(best) if s > -math.inf]
        if not ok:
            return WorkoutFit(False, note=_why_not(workout, k, layers, ws, e))
        layers.append((ws, best, back))
        prev = (ws, best)

    # backtrack the best chain
    ws, best, back = layers[-1]
    w = max(range(len(best)), key=best.__getitem__)
    chain = []
    for k in range(len(layers) - 1, -1, -1):
        ws, best, back = layers[k]
        chain.append(ws[w])
        w = back[w]
    chain.reverse()
    places = _placements(p, workout, chain)
    road = sum(_road_cost(p, i0, i1) for i0, i1, _ in chain) / len(chain)
    quality = sum(q for _, _, q in chain) / len(chain) + road
    weak, why = [], []
    calm = not p.wind_known or (sum(p.met) / max(1, len(p.met))) < CALM_MPH
    for e, (i0, i1, _), pl in zip(workout.efforts, chain, places):
        if e.prefer != "headwind" or calm:
            continue
        felt = _wmean(p.hw, p.km, i0, i1)
        met = max(_wmean(p.met, p.km, i0, i1), CALM_MPH)
        if felt < STRONG_HEADWIND_FRAC * met:
            weak.append(e.label)
            why.append(f"{e.label} only gets {max(pl.headwind_mph, 0):.0f} mph of headwind "
                       f"in a {met:.0f} mph wind")
    return WorkoutFit(True, places, quality, note="; ".join(why), weak=weak,
                      road_cost=road)


def _why_not(workout, k, layers, ws, e) -> str:
    """Why effort k (0-based) couldn't be placed, in the rider's words."""
    word = _PREFER_WORD.get(e.prefer, "")
    kind = f"straight {word} stretch" if word else "straight stretch"
    dur = f"{e.duration_min:g}"
    # how many such stretches exist at all (non-overlapping, ignoring order/gaps)
    first = layers[0][0] if layers else ws
    count, end = 0, -1
    for i0, i1, _ in sorted(first, key=lambda w: w[1]):
        if i0 >= end:
            count, end = count + 1, i1
    n = len(workout.efforts)
    if count == 0:
        return f"no {kind} of {dur}+ min after the warm-up"
    if count < n:
        num = "one" if count == 1 else str(count)
        return f"only {num} {kind}{'' if count == 1 else 'es'} of {dur}+ min"
    return (f"can't fit {e.label} with a {workout.min_gap_min:g} min gap after the "
            f"previous effort")


def _placements(p: Profile, workout: Workout, chain) -> list:
    """Placements for the chosen windows, with the ride clock re-timed so efforts are
    ridden at their own speed (and everything between at the base pace)."""
    speed_at = [None] * len(p.pts)
    for e, (i0, i1, _) in zip(workout.efforts, chain):
        mph = effort_speed_mph(p.speed_mph, e.mid_pct)
        for k in range(i0, i1):
            speed_at[k] = mph
    clock = [0.0]
    for k in range(len(p.pts) - 1):
        mph = speed_at[k] or p.speed_mph
        d = p.km[k + 1] - p.km[k]
        clock.append(clock[-1] + d / (ground_speed_mph(mph, p.hw[k]) * _MPH_TO_KMH))
    out = []
    for e, (i0, i1, _) in zip(workout.efforts, chain):
        mean_brg = _mean_bearing(p, i0, i1)
        rated, why = road_quality(p, i0, i1)
        out.append(Placement(
            label=e.label, start_km=p.km[i0], end_km=p.km[i1],
            start_min=clock[i0] * 60, end_min=clock[i1] * 60,
            road=shown(p.names[i0]), direction=_compass8(mean_brg),
            headwind_mph=_wmean(p.raw, p.km, i0, i1), grade_pct=_grade(p, i0, i1),
            until=_until(p, i1), i0=i0, i1=i1,
            lat=p.pts[i0][0], lng=p.pts[i0][1],
            end_lat=p.pts[i1][0], end_lng=p.pts[i1][1],
            road_quality=rated, road_note=why))
    return out


def _mean_bearing(p: Profile, i, j) -> float:
    x = y = 0.0
    for k in range(i, j):
        d = p.km[k + 1] - p.km[k]
        x += d * math.sin(math.radians(p.brg[k]))
        y += d * math.cos(math.radians(p.brg[k]))
    return math.degrees(math.atan2(x, y)) % 360


# --------------------------------------------------------------------------- #
# Ranking
# --------------------------------------------------------------------------- #
def fit_bonus(fit) -> float:
    """What a fit adds to its route's score. The roads under the efforts choose where on a
    route they go; between routes the wind decides (owner's rule) and they only break
    near-ties."""
    return W_EFFORT * fit.quality - ROAD_TIE * min(1.0, fit.road_cost)


def apply_workout(ranked, wind: Wind, workout: Workout, speed_mph: float):
    """Fit the workout on every route, add the effort-fit bonus to its score and
    re-rank: routes that fit every effort first, then by score. Sets `c.workout_fit`.
    Returns the new ranking. With no efforts, returns `ranked` untouched."""
    if not workout or not workout.efforts:
        return ranked
    for c in ranked:
        try:
            c.workout_fit = fit_workout(c, wind, workout, speed_mph)
        except Exception as exc:                 # a malformed route must not sink a plan
            c.workout_fit = WorkoutFit(False, note=f"couldn't analyse this route ({exc})")
        if c.workout_fit.fits:
            c.total_score += fit_bonus(c.workout_fit)
    # fits every effort > fits but with a weak headwind > doesn't fit; then score
    return sorted(ranked, key=lambda c: (c.workout_fit.fits, not c.workout_fit.weak,
                                         c.total_score), reverse=True)


# --------------------------------------------------------------------------- #
# When nothing fits: the nearest workouts that do
# --------------------------------------------------------------------------- #
MIN_SPLIT_MIN = 4.0           # efforts aren't split shorter than this
SHORTEN_STEPS = (0.95, 0.9, 0.85, 0.8, 0.75)
MAX_RELAX_TRIES = 64          # combinations of efforts tried with "any" (6 efforts = all)


def workout_dict(w: Workout) -> dict:
    """The JSON shape `parse_workout` reads (what a tool sends back to be resent)."""
    out = {"efforts": [], "warmup_min": w.warmup_min, "min_gap_min": w.min_gap_min}
    for e in w.efforts:
        d = {"label": e.label, "duration_min": e.duration_min,
             "target_pct_ftp": [e.lo_pct, e.hi_pct], "prefer": e.prefer}
        if e.cadence_rpm:
            d["cadence_rpm"] = e.cadence_rpm
        out["efforts"].append(d)
    if w.ftp_w:
        out["ftp_w"] = w.ftp_w
    return out


def _half(x: float) -> float:
    return round(x * 2) / 2.0


def _sets(efforts) -> str:
    """'2 x 12 min' or '20 + 10 + 10 min'."""
    durs = [f"{e.duration_min:g}" for e in efforts]
    return (f"{len(durs)} x {durs[0]} min" if len(set(durs)) == 1
            else " + ".join(durs) + " min")


def _relaxed(w: Workout):
    """[[(change, workout)]]: 'anywhere straight' for as few efforts as possible, grouped
    by how many change."""
    fussy = [k for k, e in enumerate(w.efforts) if e.prefer != "any"]
    left = MAX_RELAX_TRIES
    for size in range(1, len(fussy) + 1):
        group = []
        for ks in itertools.islice(itertools.combinations(fussy, size), max(left, 0)):
            names = " and ".join(w.efforts[k].label for k in ks)
            was = {w.efforts[k].prefer for k in ks}
            word = f" instead of {_PREFER_WORD[was.pop()]}" if len(was) == 1 else ""
            group.append((f"{names} can be on any straight stretch{word}",
                          replace(w, efforts=[replace(e, prefer="any") if k in ks else e
                                              for k, e in enumerate(w.efforts)])))
        left -= len(group)
        if group:
            yield group


def _part(label: str, j: int) -> str:
    """'SS 2' -> 'SS 2a', 'Long' -> 'Long a'."""
    return f"{label}{'' if label[-1:].isdigit() else ' '}{'abcde'[j]}"


def _split(w: Workout):
    """More, shorter efforts with (nearly) the same work time."""
    n, first = len(w.efforts), w.efforts[0]
    same = all(replace(e, label="") == replace(first, label="") for e in w.efforts)
    total = sum(e.duration_min for e in w.efforts)
    counts = [1] * n
    for extra in range(1, 5):
        if same:
            m = n + extra
            d = _half(total / m)
            base = re.sub(r"\s*\d+$", "", first.label).strip() or "Effort"
            new = [replace(first, label=f"{base} {k + 1}", duration_min=d) for k in range(m)]
        else:
            k = max(range(n), key=lambda i: w.efforts[i].duration_min / counts[i])
            counts[k] += 1
            new = [e if c == 1 else replace(e, label=_part(e.label, j),
                                            duration_min=_half(e.duration_min / c))
                   for e, c in zip(w.efforts, counts) for j in range(c)]
        if min(e.duration_min for e in new) < MIN_SPLIT_MIN:
            return
        if abs(sum(e.duration_min for e in new) - total) <= 0.05 * total:
            yield [(f"{_sets(new)} instead of {_sets(w.efforts)}", replace(w, efforts=new))]


def _shortened(w: Workout):
    for f in SHORTEN_STEPS:
        new = [replace(e, duration_min=max(_half(e.duration_min * f), 0.75 * e.duration_min))
               for e in w.efforts]
        if [e.duration_min for e in new] != [e.duration_min for e in w.efforts]:
            yield [(f"{_sets(new)} instead of {_sets(w.efforts)}", replace(w, efforts=new))]


def closest_fits(cands, wind: Wind, workout: Workout, speed_mph: float) -> list:
    """Up to 3 changed workouts that DO fit one of these routes (no routing): the fewest
    efforts relaxed to "any", then the same work in more, shorter efforts, then shorter
    efforts (25% at most). Every one has actually been placed on `candidate`. Suggestions
    only: [{"kind", "change", "workout" (resendable dict), "candidate", "fit"}]."""
    if not workout or not workout.efforts:
        return []
    profiles = []
    for c in cands:
        try:
            profiles.append((c, route_profile(c, wind, speed_mph)))
        except Exception:                        # a malformed route: skip it
            continue
    out = []
    for kind, groups in (("prefer", _relaxed(workout)), ("split", _split(workout)),
                         ("shorten", _shortened(workout))):
        for group in groups:                     # the smallest change first
            hits = []
            for change, w in group:
                for c, p in profiles:
                    fit = fit_workout(c, wind, w, speed_mph, p)
                    if fit.fits:
                        hits.append(((not fit.weak, c.total_score + fit_bonus(fit)),
                                     change, w, c, fit))
            if hits:
                _, change, w, c, fit = max(hits, key=lambda h: h[0])
                out.append({"kind": kind, "change": change, "workout": workout_dict(w),
                            "candidate": c, "fit": fit})
                break
    return out


def fits(c: Candidate) -> bool:
    f = getattr(c, "workout_fit", None)
    return f is None or f.fits


# --------------------------------------------------------------------------- #
# Intervals.icu workout text
# --------------------------------------------------------------------------- #
# Tokens Intervals.icu reads as a duration / distance / target / repeat: kept out of
# step labels so a road named "CR 5km" can't become part of the step.
_TOKEN = re.compile(r"^(\d+(\.\d+)?(s|m|h|km|mi|%|w|rpm|x|bpm)|z\d|\d+x\d*)$", re.I)
_SAFE = re.compile(r"[^A-Za-z0-9 .'/&-]")


_COUNTY = re.compile(r"\b(County Road|County Rd|County Highway|Co Rd|Co Hwy)\b", re.I)
_GRID = re.compile(r"\b(\d{2,5}) (North|South|East|West|N|S|E|W)\b")


def short_road(name: str) -> str:
    """'County Road 1200 East' -> 'CR 1200E' (how riders write section-line roads)."""
    s = _COUNTY.sub("CR", shown(name or ""))
    return _GRID.sub(lambda m: m.group(1) + m.group(2)[0].upper(), s)


def clean_name(name: str, limit: int = 28) -> str:
    """A road name safe for an Intervals step label (no target-like tokens), with
    county grid roads shortened ('CR 1200E')."""
    words = [w for w in short_road(name).split() if not _TOKEN.match(w.strip("(),;:"))]
    words = [w for w in _SAFE.sub(" ", " ".join(words)).split() if not _TOKEN.match(w)]
    return " ".join(words)[:limit].strip()


def _km_str(km: float) -> str:
    s = f"{km:.1f}"
    return s[:-2] if s.endswith(".0") else s


def _pct(lo, hi=None) -> str:
    lo = int(round(lo))
    if hi is None or int(round(hi)) == lo:
        return f"{lo}%"
    return f"{lo}-{int(round(hi))}%"


def _main_road(p: Profile, i, j) -> str:
    """The road ridden furthest between profile points i and j."""
    far: dict = {}
    for k in range(i, min(j, len(p.pts) - 1)):
        nm = shown(p.names[k])
        if nm:
            far[nm] = far.get(nm, 0.0) + p.km[k + 1] - p.km[k]
    return max(far, key=far.get) if far else ""


def step_label(label: str, limit: int = 20) -> str:
    """'SS 1' -> 'SS-1': the effort's label, number kept, for a step line.

    The number is joined on with a hyphen because a bare one could be read together
    with what follows it ("SS 2 5.8km", "Tempo 1 Mill St"): Intervals.icu's parsing of
    that isn't documented, and a number inside a word is safe either way."""
    words = [w for w in clean_name(label, 60).split()]
    out = []
    for w in words:
        if out and re.fullmatch(r"\d+(\.\d+)?[a-e]?", w):
            out[-1] += "-" + w
        else:
            out.append(w)
    text = " ".join(out)
    if text[:1].isdigit():                       # "- 30/30 ..." could read as a step part
        text = "Effort " + text
    m = re.search(r"-\d+$", text)
    if len(text) > limit and m:                  # shorten the words, never the number
        return text[:limit - len(m.group())].rstrip(" -") + m.group()
    return text[:limit].strip() or "Effort"


def _short_label(label: str, limit: int = 6) -> str:
    """'Threshold 2' -> 'Thres2': a head-unit course point name, number kept."""
    s = re.sub(r"\s+", "", label)
    m = re.search(r"\d+$", s)
    if len(s) <= limit or not m or len(m.group()) >= limit:
        return s[:limit]
    return s[:limit - len(m.group())] + m.group()


def workout_steps(c: Candidate, wind: Wind, workout: Workout, speed_mph: float,
                  fit: WorkoutFit | None = None) -> list:
    """[(label, km, pct_text, cadence)] distance steps covering the whole route.
    Boundaries are rounded to 0.1 km cumulatively, so the steps add up to the route's
    length (rounded) exactly."""
    p = route_profile(c, wind, speed_mph)
    total = p.km[-1]
    workout = workout or Workout([])
    fit = fit if fit is not None else (getattr(c, "workout_fit", None)
                                       or fit_workout(c, wind, workout, speed_mph, p))
    places = fit.placements if fit.fits else []
    cool = min(COOLDOWN_KM, total / 4)

    def at(km):          # the profile index nearest a km mark
        return min(range(len(p.km)), key=lambda i: abs(p.km[i] - km))

    # the warm-up is `warmup_min` long; riding between it and the first effort (or the
    # cooldown) is Endurance, not more warm-up
    warm_km = 0.0
    if workout.warmup_min > 0:
        warm_i = next((i for i, t in enumerate(p.t) if t * 60 >= workout.warmup_min),
                      len(p.t) - 1)
        warm_km = min(p.km[warm_i], (total - cool) / 2)

    marks = []           # (start_km, label, pct, cadence)
    if places:
        marks.append((0.0, "Warmup", _pct(*WARMUP_PCT), None))
        if places[0].start_km - warm_km >= MIN_STEP_KM:
            marks.append((warm_km, "Endurance", _pct(*HOME_PCT), None))
        for k, (e, pl) in enumerate(zip(workout.efforts, places)):
            road = clean_name(pl.road)
            marks.append((pl.start_km, f"{step_label(e.label)} {road}".strip(),
                          _pct(e.lo_pct, e.hi_pct), e.cadence_rpm))
            nxt = places[k + 1].start_km if k + 1 < len(places) else total - cool
            via = clean_name(_main_road(p, pl.i1, at(nxt)))
            if k + 1 < len(places):
                marks.append((pl.end_km, f"Easy via {via}".strip() if via else "Easy",
                              _pct(*EASY_PCT), None))
            else:
                # a long step named after one road misleads: just "Endurance Home"
                marks.append((pl.end_km, "Endurance Home", _pct(*HOME_PCT), None))
    else:
        if warm_km > 0.05:
            marks.append((0.0, "Warmup", _pct(*WARMUP_PCT), None))
        # one long step: naming it after a single road misleads ("Endurance West
        # Baker Road 44km"), so it's just "Endurance"
        marks.append((warm_km, "Endurance", _pct(*HOME_PCT), None))
    marks.append((total - cool, "Cooldown", _pct(COOLDOWN_PCT), None))

    bounds = [round(m[0], 1) for m in marks] + [round(total, 1)]
    steps = []
    for (km0, label, pct, cad), b0, b1 in zip(marks, bounds, bounds[1:]):
        if b1 - b0 >= 0.05:
            steps.append((label, round(b1 - b0, 1), pct, cad))
    return steps


def step_line(label, km, pct, cadence=None) -> str:
    """'- Tempo-1 Race St 6.9km 78-83% 78rpm'."""
    rpm = f" {cadence}rpm" if cadence else ""
    return f"- {label} {_km_str(km)}km {pct}{rpm}"


def _effort_line(pl: Placement) -> str:
    road = clean_name(pl.road, 40) or "the unnamed road"
    return (f"{pl.label}: {pl.direction} on {road} (~km {pl.start_km:.0f}) "
            f"until {_clean_header(short_road(pl.until))}.")


_HEADER_TOKEN = re.compile(r"\b\d+(\.\d+)? ?(mi|km|m|s|h|x|%|w|rpm)\b", re.I)


def _clean_header(text: str) -> str:
    """Header text without anything Intervals could read as a step part (a repeat
    '3x', a distance '33.4 mi', a target '80%'): the owner's headers carry none."""
    text = _HEADER_TOKEN.sub("", text)
    return " ".join(w for w in text.split() if w not in ("·", "-", "|"))


def intervals_text(c: Candidate, wind: Wind, workout: Workout | None, speed_mph: float,
                   *, route_name: str = "", route_link: str = "",
                   start_name: str = "") -> str:
    """An Intervals.icu workout description for route `c`, distance-based steps."""
    workout = workout or Workout([])
    fit = getattr(c, "workout_fit", None) or fit_workout(c, wind, workout, speed_mph)
    where = f" from {start_name}" if start_name else ""
    route = route_link or route_name or "this route"
    head = [f"Route: {_clean_header(route)}{where}. Distance-based steps matched to the "
            f"route. Start the workout and course together"
            f"{' at ' + start_name if start_name else ''}."]
    if fit.fits and fit.placements:
        head.append("")
        head += [_effort_line(pl) for pl in fit.placements]
    elif workout.efforts:
        head.append("")
        head.append(f"Efforts don't fit this route cleanly ({fit.note}); "
                    f"ride them by time where the road allows.")
    steps = workout_steps(c, wind, workout, speed_mph, fit)
    lines = head + [""] + [step_line(*s) for s in steps]
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Course points (TCX / GPX) at each effort's start and end
# --------------------------------------------------------------------------- #
def effort_course_points(fit: WorkoutFit | None, workout: Workout | None) -> list:
    """Cue-shaped dicts (cues.make_cues format + a short `name`) for each effort's start
    and end, so the head unit shows 'Tempo 1 start' on the map."""
    if not fit or not fit.fits or not fit.placements:
        return []
    efforts = workout.efforts if workout else []
    out = []
    for k, pl in enumerate(fit.placements):
        e = efforts[k] if k < len(efforts) else None
        short = _short_label(pl.label)
        target = f" {_pct(e.lo_pct, e.hi_pct)}" if e else ""
        dur = f" {e.duration_min:g} min" if e else ""
        out.append({"i": pl.i0, "lat": pl.lat, "lng": pl.lng, "km": pl.start_km,
                    "type": "Generic", "road": "", "name": f"{short} go"[:10],
                    "text": f"{pl.label} start:{dur}{target}"})
        out.append({"i": pl.i1, "lat": pl.end_lat, "lng": pl.end_lng, "km": pl.end_km,
                    "type": "Generic", "road": "", "name": f"{short} end"[:10],
                    "text": f"{pl.label} end"})
    return out


def merged_cues(c: Candidate, fit: WorkoutFit | None, workout: Workout | None) -> list:
    """The route's turn cues plus the effort points, in distance order."""
    base = make_cues(c.coords, c.road_names) if c.road_names else []
    return sorted(base + effort_course_points(fit, workout), key=lambda q: q["km"])


def route_length_km(c: Candidate) -> float:
    """Length along the line the course file carries (what the steps add up to)."""
    return _polyline_km(c.coords)


WIND_SIDE_COS = 0.38          # |headwind| / wind above this = head- or tailwind (map's cutoff)


def wind_shares(c: Candidate, wind: Wind, speed_mph: float) -> dict:
    """Share of the route ridden into a headwind / with a tailwind (the rest is
    crosswind or calm), by the same rule as the map's wind badges."""
    p = route_profile(c, wind, speed_mph)
    head = tail = 0.0
    for k in range(len(p.pts) - 1):
        d = p.km[k + 1] - p.km[k]
        if p.met[k] < CALM_MPH:
            continue
        r = p.raw[k] / p.met[k]
        if r > WIND_SIDE_COS:
            head += d
        elif r < -WIND_SIDE_COS:
            tail += d
    total = max(p.km[-1], 1e-6)
    return {"headwind_pct": round(100 * head / total), "tailwind_pct": round(100 * tail / total)}
