"""Route names: a short, memorable name for every route, the way a club names its
rides ("Philo-Tolono Loop", "Tour de Urbana", "Homer Hustle").

Works anywhere, offline: the places come from a bundled GeoNames list
(`data/places.tsv.gz`, every place worldwide with 500+ people, CC BY 4.0; rebuilt
by `scripts/build_places.py`). No lookups happen while planning.

For each route we find the places it passes through, pick an ANCHOR (the passed
place farthest from the start, skipping the start's own town unless nothing else
is near) and, on loops, a second place on the other side. Those facts plus the
route's shape, length and wind story fill a pattern. The pattern is chosen from a
hash of the route's coordinates, so the same route always gets the same name, and
the routes of one plan never share a name. Names only ever use places from the
list (or a compass direction when no place is in range).
"""
from __future__ import annotations

import gzip
import hashlib
import math
import threading
import unicodedata
from array import array
from bisect import bisect_left, bisect_right
from pathlib import Path

DATA_FILE = Path(__file__).resolve().parent / "data" / "places.tsv.gz"

CELL_DEG = 0.1            # grid cell size of the place index
SAMPLE_KM = 0.25          # route sampled every ~250 m when looking for places
START_TOWN_KM = 3.0       # a place this close to the start is "the start's town"...
NEAR_EXTRA_KM = 2.0       # ...a place this much beyond its pass radius is "near"
                          # (farm-country routes skirt villages rather than enter them)
MAX_NAME = 30             # longest name we'll use
LONG_KM = 90.0            # "The Long Way to A" from this distance
SHORT_KM = 30.0           # "Quick Spin to A" up to this distance
SMALL_BLOCK_KM = 40.0     # rectangles: "Small Block" up to, "Big Block" from...
BIG_BLOCK_KM = 80.0
TAILWIND_HOME_MPH = 6.0   # mean tailwind on the way back that makes the story
HEADWIND_OUT_MPH = 10.0   # mean headwind on the way out that makes the story
KM_PER_DEG = 111.32


def pass_radius_km(pop: int) -> float:
    """How close the route must come to a place's point to "pass through" it:
    about 1.2 km for a village, growing with size (a city's point is its centre)."""
    return min(4.0, 1.2 + 0.6 * max(0.0, math.log10(max(pop, 1) / 500.0)))


MAX_RADIUS_KM = pass_radius_km(10 ** 9)


class PlaceIndex:
    """Places in a lat/lng grid. Built from (name, lat, lng, population) rows.
    Kept lean (~25 MB for the full list): parallel arrays sorted by grid cell, plus
    a sorted array of the occupied cells and where each one's places start."""

    def __init__(self, rows):
        rows = sorted(rows, key=lambda r: self._key(r[1], r[2]))
        self.names = [r[0] for r in rows]
        self.lat = array("d", (r[1] for r in rows))
        self.lng = array("d", (r[2] for r in rows))
        self.pop = array("q", (int(r[3]) for r in rows))
        self.keys, self.starts = array("q"), array("q")
        for i, r in enumerate(rows):
            key = self._key(r[1], r[2])
            if not self.keys or self.keys[-1] != key:
                self.keys.append(key)
                self.starts.append(i)
        self.starts.append(len(rows))

    @staticmethod
    def _cell(lat, lng):
        return (math.floor(lat / CELL_DEG), math.floor(lng / CELL_DEG))

    @classmethod
    def _key(cls, lat, lng):
        ci, cj = cls._cell(lat, lng)
        return ci * 10_000 + cj                 # cj in [-1800, 1800): no overlap

    def near(self, lat, lng, km):
        """Indices of places in the grid cells within `km` of (lat, lng)."""
        dlat = km / KM_PER_DEG
        dlng = km / (KM_PER_DEG * max(0.05, math.cos(math.radians(lat))))
        ci0, cj0 = self._cell(lat - dlat, lng - dlng)
        ci1, cj1 = self._cell(lat + dlat, lng + dlng)
        for ci in range(ci0, ci1 + 1):
            lo = bisect_left(self.keys, ci * 10_000 + cj0)
            hi = bisect_right(self.keys, ci * 10_000 + cj1)
            if lo < hi:
                yield from range(self.starts[lo], self.starts[hi])


def _read_rows(path):
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            f = line.rstrip("\n").split("\t")
            if len(f) >= 4:
                yield f[0], float(f[1]), float(f[2]), int(f[3])


_index = None
_lock = threading.Lock()


def place_index():
    """The bundled place index, loaded once (thread-safe). None if the data file is
    missing, in which case routes get compass names."""
    global _index
    if _index is None:
        with _lock:
            if _index is None:
                try:
                    _index = PlaceIndex(_read_rows(DATA_FILE))
                except OSError:
                    _index = PlaceIndex([])
    return _index


def preload():
    """Start loading the place index in the background (call early in a plan so the
    ~1 s load overlaps the network calls)."""
    if _index is None:
        threading.Thread(target=place_index, daemon=True).start()


# --------------------------------------------------------------------------- #
# Geometry
# --------------------------------------------------------------------------- #
def _km(a, b):
    """Flat-earth distance (fine at the few-km scale this module works at)."""
    x = (b[1] - a[1]) * math.cos(math.radians((a[0] + b[0]) / 2))
    return KM_PER_DEG * math.hypot(b[0] - a[0], x)


def _bearing(a, b):
    x = (b[1] - a[1]) * math.cos(math.radians((a[0] + b[0]) / 2))
    return math.degrees(math.atan2(x, b[0] - a[0])) % 360


def _samples(coords):
    """Route points ~SAMPLE_KM apart (by distance, not index), with each one's
    position along the route."""
    if not coords:
        return []
    out = [(coords[0], 0)]
    acc = 0.0
    for i in range(1, len(coords)):
        step = _km(coords[i - 1], coords[i])
        acc += step
        if step > SAMPLE_KM:                    # a long straight: fill it in
            n = int(step / SAMPLE_KM)
            a, b = coords[i - 1], coords[i]
            for k in range(1, n + 1):
                t = k / (n + 1)
                out.append(((a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])), i))
            acc = 0.0
        if acc >= SAMPLE_KM:
            out.append((coords[i], i))
            acc = 0.0
    out.append((coords[-1], len(coords) - 1))
    return out


_COMPASS_8 = ["North", "Northeast", "East", "Southeast", "South", "Southwest",
              "West", "Northwest"]


def _compass_word(deg):
    return _COMPASS_8[int((deg % 360) / 45 + 0.5) % 8]


# --------------------------------------------------------------------------- #
# Facts about a route
# --------------------------------------------------------------------------- #
class _Place:
    __slots__ = ("name", "pt", "pop", "from_start", "order", "through")

    def __init__(self, name, pt, pop, from_start, order, through=True):
        self.name, self.pt, self.pop = name, pt, pop
        self.from_start, self.order, self.through = from_start, order, through


def passed_places(coords, index, extra_km=NEAR_EXTRA_KM):
    """Places the route passes through (within their pass radius: `through`) or
    near (up to `extra_km` beyond it), each once, with how far it is from the start
    and where along the route it comes (closest approach)."""
    if not coords or index is None:
        return []
    start = coords[0]
    best: dict = {}                             # place index -> (dist, order)
    for pt, order in _samples(coords):
        for i in index.near(pt[0], pt[1], MAX_RADIUS_KM + extra_km):
            p = (index.lat[i], index.lng[i])
            d = _km(pt, p)
            if (d <= pass_radius_km(index.pop[i]) + extra_km
                    and (i not in best or d < best[i][0])):
                best[i] = (d, order)
    out = []
    for i, (d, order) in best.items():
        p = (index.lat[i], index.lng[i])
        out.append(_Place(index.names[i], p, index.pop[i], _km(start, p), order,
                          through=d <= pass_radius_km(index.pop[i])))
    return out


def start_town(coords, index):
    """The start's own town: the place nearest the start, if the start is inside
    its pass radius (scaled up: a city's edge is far from its centre) or within
    START_TOWN_KM. Returns (name, pass radius km), or None if the start is out in
    the country."""
    if not coords or index is None:
        return None
    s = coords[0]
    best, best_ratio = None, None
    for i in index.near(s[0], s[1], max(START_TOWN_KM, 2 * MAX_RADIUS_KM)):
        d = _km(s, (index.lat[i], index.lng[i]))
        r = pass_radius_km(index.pop[i])
        reach = max(START_TOWN_KM, 2 * r)
        if d <= reach and (best_ratio is None or d / reach < best_ratio):
            best, best_ratio = (index.names[i], r), d / reach
    return best


class RouteFacts:
    """What a name is built from. `anchor`/`second` are place names or None."""

    def __init__(self, anchor=None, second=None, anchor_is_start=False, shape="loop",
                 distance_km=0.0, head_out_mph=0.0, head_back_mph=0.0, bearing=0.0):
        self.anchor, self.second = anchor, second
        self.anchor_is_start = anchor_is_start
        self.anchor_through = True              # the route enters the anchor (not
                                                # just skirts it)
        self.shape, self.distance_km = shape, distance_km
        self.head_out_mph, self.head_back_mph = head_out_mph, head_back_mph
        self.bearing = bearing                  # start -> farthest point of the route


def route_facts(cand, index):
    """Work out a route's naming facts from a Candidate-like object (coords, shape,
    distance_km, head_out_mph, head_back_mph)."""
    coords = list(cand.coords or [])
    start = coords[0] if coords else (0.0, 0.0)
    far = max(coords, key=lambda p: _km(start, p)) if coords else start
    facts = RouteFacts(shape=_shape_kind(cand.shape), distance_km=cand.distance_km,
                       head_out_mph=getattr(cand, "head_out_mph", 0.0) or 0.0,
                       head_back_mph=getattr(cand, "head_back_mph", 0.0) or 0.0,
                       bearing=_bearing(start, far))
    places = passed_places(coords, index)
    home = start_town(coords, index)
    home_name, home_r = home if home else (None, 0.0)
    # the start's town and the places that run into it (a twin city, a suburb)
    away = [p for p in places if p.name != home_name and p.from_start
            > max(START_TOWN_KM, 2 * home_r + pass_radius_km(p.pop))]
    if not away:
        if home_name is not None:
            facts.anchor, facts.anchor_is_start = home_name, True
        return facts
    anchor = max(away, key=lambda p: (p.from_start, p.pop, p.name))
    facts.anchor, facts.anchor_through = anchor.name, anchor.through
    if facts.shape in ("loop", "rectangle"):
        # a second place on the other side: well out from the start, well apart
        # from the anchor, and a different name
        others = [p for p in away if p.name != anchor.name
                  and p.from_start >= 0.4 * anchor.from_start
                  and _km(p.pt, anchor.pt) >= max(4.0, 0.3 * anchor.from_start)]
        if others:
            second = max(others, key=lambda p: (_km(p.pt, anchor.pt), p.pop, p.name))
            # in the order the route visits them
            pair = sorted([anchor, second], key=lambda p: p.order)
            facts.anchor, facts.second = anchor.name, second.name
            facts.pair = (pair[0].name, pair[1].name)
    return facts


def _shape_kind(shape):
    s = (shape or "").lower()
    if "out" in s and "back" in s:
        return "out-and-back"
    if "lollipop" in s:
        return "lollipop"
    if "rect" in s:
        return "rectangle"
    return "loop"


# --------------------------------------------------------------------------- #
# Patterns
# --------------------------------------------------------------------------- #
# Alliteration words by first letter. Letters with no good word are left out (the
# pattern is skipped for those places rather than forced).
ALLITERATION = {
    "A": ["Amble", "Adventure"], "B": ["Blast", "Breeze", "Bash"],
    "C": ["Cruise", "Classic", "Circuit"], "D": ["Dash", "Dart"],
    "E": ["Escape", "Express"], "F": ["Flyer", "Fondo"],
    "G": ["Getaway", "Gallop", "Grind"], "H": ["Hustle", "Hammer"],
    "J": ["Jaunt", "Jam"], "K": ["Kicker"], "L": ["Lark", "Lap", "Loop"],
    "M": ["Meander", "Mash"], "O": ["Outing", "Odyssey"],
    "P": ["Pedal", "Paceline", "Prowl"], "R": ["Rambler", "Romp", "Roll"],
    "S": ["Sprint", "Spin", "Scramble"], "T": ["Trek", "Tempo", "Tour"],
    "V": ["Voyage", "Velo"], "W": ["Wander", "Whirl"], "Z": ["Zip", "Zoom"],
}


LOOP_WORDS = {"Loop", "Lap", "Circuit"}     # not for an out-and-back


def _initial(name):
    """First letter folded to plain A-Z ("Évian" -> "E"), or "" if not Latin."""
    folded = unicodedata.normalize("NFKD", name or "")
    for ch in folded:
        if ch.isalpha():
            return ch.upper() if "A" <= ch.upper() <= "Z" else ""
    return ""


def _shape_word(facts):
    return {"loop": "Loop", "rectangle": "Block", "lollipop": "Lollipop",
            "out-and-back": "Out & Back"}[facts.shape]


def candidate_names(facts, h=0):
    """Every name this route could carry, as (weight, name), best patterns weighted
    up. `h` (the route's hash) picks among alliteration words."""
    out = []
    A, B = facts.anchor, facts.second
    word = _shape_word(facts)
    if A:
        if B:
            a, b = getattr(facts, "pair", (A, B))
            out.append((4, f"{a}–{b} {word}"))
        out.append((3, f"{A} {word}"))
        if facts.shape in ("loop", "rectangle") and (facts.anchor_through
                                                     or facts.anchor_is_start):
            out.append((2, f"Tour de {A}"))
        words = [w for w in ALLITERATION.get(_initial(A), [])
                 if facts.shape != "out-and-back" or w not in LOOP_WORDS]
        if words:
            out.append((2, f"{A} {words[h % len(words)]}"))
        if not facts.anchor_is_start:
            if facts.head_back_mph <= -TAILWIND_HOME_MPH:
                out.append((3, f"Tailwind Home from {A}"))
            if facts.head_out_mph >= HEADWIND_OUT_MPH:
                out.append((3, f"Into the Wind to {A}"))
            if facts.distance_km >= LONG_KM:
                out.append((2, f"The Long Way to {A}"))
            elif facts.distance_km <= SHORT_KM:
                out.append((2, f"Quick Spin to {A}"))
    if facts.shape == "rectangle":
        if facts.distance_km <= SMALL_BLOCK_KM:
            out.append((1 if A else 3, "Small Block"))
        elif facts.distance_km >= BIG_BLOCK_KM:
            out.append((1 if A else 3, "Big Block"))
    # fallbacks: the second place on its own, then compass names
    if B:
        out.append((0, f"{B} {word}"))
        if facts.shape in ("loop", "rectangle"):
            out.append((0, f"Tour de {B}"))
    compass = _compass_word(facts.bearing)
    # with no place out on the ride (or only the start's own town), the direction
    out.append((3 if not A or facts.anchor_is_start else 0, f"{compass} {word}"))
    out.append((0, f"Big {compass} {word}" if facts.distance_km >= LONG_KM / 2
                else f"Little {compass} {word}"))
    seen, uniq = set(), []
    for w, n in out:
        if len(n) <= MAX_NAME and n not in seen:
            seen.add(n)
            uniq.append((w, n))
    return uniq


def route_hash(coords):
    """A stable hash of a route's shape (not Python's salted hash())."""
    coords = list(coords or [])
    step = max(1, len(coords) // 64)
    text = ";".join(f"{lat:.4f},{lng:.4f}" for lat, lng in coords[::step])
    return int(hashlib.sha1(text.encode()).hexdigest()[:12], 16)


WIND_PREFIXES = ("Tailwind Home from ", "Into the Wind to ")


def _weighted_pick(weighted, r):
    total = sum(w for w, _ in weighted)
    if not total:
        return None
    r %= total
    for w, n in weighted:
        if r < w:
            return n
        r -= w
    return None


def ordered_names(facts, h):
    """This route's names in preference order: a hash-weighted pick first, then the
    rest by weight. The same route always gets the same order.

    The pick is made among the patterns that don't depend on the wind, so a breezier
    day can't shuffle "Homer Hustle" into "Homer Loop". A wind story ("Tailwind Home
    from A") then takes over only for routes whose hash says so (about half), and is
    otherwise kept as a fallback."""
    names = candidate_names(facts, h)
    steady = [(w, n) for w, n in names if w > 0 and not n.startswith(WIND_PREFIXES)]
    windy = [n for w, n in names if w > 0 and n.startswith(WIND_PREFIXES)]
    first = _weighted_pick(steady, h >> 8)
    if windy and (h >> 40) & 1:
        first = windy[(h >> 41) % len(windy)]
    rest = [n for _, n in sorted(names, key=lambda wn: -wn[0]) if n != first]
    return ([first] if first else []) + rest


def name_routes(cands, index=None):
    """Name routes, in order (put the ones shown first first: they get first pick).
    Returns a list of names, all different. A route with a `label` (a club route's
    own name) keeps that name."""
    index = place_index() if index is None else index
    used, names = set(), []
    for c in cands:
        label = (getattr(c, "label", "") or "").strip()
        if label:
            prefs = [label]
        else:
            h = route_hash(c.coords)
            prefs = ordered_names(route_facts(c, index), h)
        name = next((n for n in prefs if n not in used), None)
        if name is None:                        # every pattern taken: number it
            base, k = prefs[0], 2
            while f"{base} {_roman(k)}" in used:
                k += 1
            name = f"{base} {_roman(k)}"
        used.add(name)
        names.append(name)
    return names


def _roman(k):
    vals = [(10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")]
    out = ""
    for v, s in vals:
        while k >= v:
            out, k = out + s, k - v
    return out


def name_plan(options, ranked, index=None):
    """Set `.name` on every ranked candidate and every option (options first, so the
    routes a rider sees first get first pick of the names)."""
    order, seen = [], set()
    for c in [o.candidate for o in options] + list(ranked):
        if id(c) not in seen:
            seen.add(id(c))
            order.append(c)
    for c, n in zip(order, name_routes(order, index)):
        c.name = n
    for o in options:
        o.name = o.candidate.name
