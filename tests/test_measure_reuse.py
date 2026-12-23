"""Offline tests: scoring reuses a route's measurements only while nothing changed.
"""

import pytest

from windroute import scoring
from windroute.models import Candidate, Wind, WindField

LINE = [(40.0, -88.0), (40.1, -88.0), (40.1, -87.9), (40.0, -87.9), (40.0, -88.0)]


def route(line=LINE):
    return Candidate(coords=list(line), distance_km=40, ascent_m=0, unpaved_frac=0,
                     paved_frac=1, shape="loop")


def score(c, wind, speed=18.0):
    scoring.evaluate([c], wind, "road", 40.0, speed_mph=speed)
    return c.total_score, c.wind_score, c.head_out_mph, c.ride_hours, c.wind_mph


@pytest.fixture
def rides(monkeypatch):
    """Counts how often a route is really ridden through the wind."""
    calls = []
    real = scoring.timed_wind_score
    monkeypatch.setattr(scoring, "timed_wind_score",
                        lambda *a, **k: calls.append(1) or real(*a, **k))
    return calls


def test_scoring_again_reuses_and_restores_the_measurements(rides):
    c, wind = route(), Wind(0, 12, 12, "")
    first = score(c, wind)
    c.ride_hours = 99.0                               # as ranking by ride time does
    assert score(c, wind) == first
    assert len(rides) == 1


def test_a_new_wind_pace_or_line_is_measured_afresh(rides):
    c, north = route(), Wind(0, 12, 12, "")
    score(c, north)
    west = Wind(270, 12, 12, "")
    assert score(c, west) == score(route(), west)
    assert score(c, west, 24.0) == score(route(), west, 24.0)
    west.field = WindField(points=[(40.0, -88.0)], hours=[0.0], u=[[-9.0]], v=[[4.0]])
    assert score(c, west, 24.0) == score(route(), west, 24.0)
    c.coords.pop()                                    # edited in place
    assert score(c, west, 24.0) == score(route(LINE[:-1]), west, 24.0)
    assert len(rides) == 9
