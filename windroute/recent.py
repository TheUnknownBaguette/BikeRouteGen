"""How much of a route repeats roads from the rider's last few rides (`avoid_recent`).

Opt-in, and small next to the wind (owner's rule: wind over roads): it settles between
routes with a similar wind line. The first few km from the start don't count, since
every ride leaves by the same streets.
"""
from __future__ import annotations

import math

from .geometry import _haversine_km

NEAR_START_KM = 3.0
W_RECENT = 0.15               # score lost by a route that repeats every road
CELL_DEG = 0.0004             # ~40 m; a match is the same or a touching cell
STEP_KM = 0.03


def _points(coords, step_km=STEP_KM):
    """(point, km it stands for) along the line, close together however sparse it is."""
    for a, b in zip(coords, coords[1:]):
        d = _haversine_km(a, b)
        n = max(1, math.ceil(d / step_km))
        for k in range(n):
            t = (k + 0.5) / n
            yield (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])), d / n


def _cell(p):
    return round(p[0] / CELL_DEG), round(p[1] / CELL_DEG)


def cells(routes) -> set:
    """The cells these past routes (lists of points) ran through, and their neighbours."""
    ridden = {_cell(p) for r in routes for p, _ in _points(r)}
    return {(i + di, j + dj) for i, j in ridden for di in (-1, 0, 1) for dj in (-1, 0, 1)}


def share(coords, ridden: set) -> float:
    """The share (0..1) of a route, past its first / last NEAR_START_KM, on those roads."""
    total = again = 0.0
    for p, km in _points(coords):
        if _haversine_km(p, coords[0]) < NEAR_START_KM:
            continue
        total += km
        if _cell(p) in ridden:
            again += km
    return again / total if total else 0.0
